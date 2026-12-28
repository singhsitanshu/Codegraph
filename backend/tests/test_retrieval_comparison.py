"""Compare the default search by words with search by faked embeddings.

One small shop is ingested both ways into Neo4j and asked the same questions.
The fake embedding knows which words mean the same, and sees only what the real
one is given: a function's name and path. It stands in for a good model but does
not measure one. Run with ``pytest -s`` to see the comparison.
"""

import asyncio
import hashlib
import re
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import pytest
from neo4j import Driver

from app.agent.hybrid import search_code
from app.agent.search_candidates import Search, find_candidates, rank_by_calls
from app.agent.search_text import parse_queries, word_stems
from app.agent.source_reading import SourceReading
from app.config import settings
from app.database.driver import close_neo4j_driver
from app.embeddings.constants import EMBEDDING_DIMENSIONS
from app.graph.schema import initialize_database
from app.graph.writer import delete_repository_graph
from app.ingestion.graph_ingestion import rebuild_repository_graph
from app.parsing.parser import CodeParser
from app.parsing.source_identity import identify_parsed_source


FILES = {
    "shop/auth/passwords.py": '''
def hash_password(password, salt):
    """Derive a slow digest so stolen databases are hard to crack."""
    return pbkdf2("sha256", password, salt, 600_000)


def verify_password(password, stored):
    return compare_digest(hash_password(password, stored.salt), stored.digest)
''',
    "shop/auth/sessions.py": '''
class SessionStore:
    def create(self, user):
        token = token_urlsafe(32)
        self.redis.set(token, user.id, ex=3600)
        return token

    def revoke(self, token):
        self.redis.delete(token)


def authenticate(request, store):
    user_id = store.redis.get(request.headers["Authorization"])
    if user_id is None:
        raise PermissionError("invalid credentials")
    return user_id
''',
    "shop/cart.py": '''
class Cart:
    def add_item(self, product, quantity):
        reserve_stock(product, quantity)
        self.items.append((product, quantity))

    def subtotal(self):
        return sum(product.price * quantity for product, quantity in self.items)


def merge_guest_cart(guest, user_cart):
    """Keep what a visitor picked before signing in."""
    for product, quantity in guest.items:
        user_cart.add_item(product, quantity)
''',
    "shop/pricing.py": '''
def apply_coupon(total, coupon):
    if coupon.expires_at < now():
        raise ValueError("coupon has expired")
    return total * (1 - coupon.percent / 100)


def sales_tax(total, region):
    return round(total * TAX_RATES[region], 2)
''',
    "shop/inventory.py": '''
def reserve_stock(product, quantity):
    with lock(f"stock:{product.id}"):
        if product.available < quantity:
            raise OutOfStock(product.id)
        product.available -= quantity


def restock(product, quantity):
    product.available += quantity
''',
    "shop/payments/gateway.py": '''
def charge_card(card, amount):
    return with_retries(lambda: post("/charges", {"card": card, "amount": amount}))


def refund_payment(charge_id, amount):
    return post(f"/charges/{charge_id}/refunds", {"amount": amount})
''',
    "shop/payments/webhook.py": '''
def handle_event(body, signature):
    expected = hmac_new(SECRET, body, "sha256").hexdigest()
    if not compare_digest(expected, signature):
        raise PermissionError("signature mismatch")
    dispatch(body)
''',
    "shop/net.py": '''
def with_retries(call, attempts=3):
    for attempt in range(attempts):
        try:
            return call()
        except ConnectionError:
            sleep(2 ** attempt)  # exponential backoff
    raise TimeoutError("gave up")


class RateLimiter:
    def allow(self, client):
        self.tokens[client] = min(self.burst, self.tokens[client] + self.refill())
        return self.tokens[client] >= 1
''',
    "shop/mail.py": '''
def send_receipt(order):
    deliver(order.user.address, render("receipt.html", order=order))


def send_reset_link(user):
    deliver(user.address, render("reset.html", token=sign(user.id)))
''',
    "shop/reports.py": '''
def export_orders(orders, stream):
    writer = csv_writer(stream)
    for order in orders:
        writer.writerow([order.id, order.total])


def best_sellers(orders, limit):
    return Counter(line.product for order in orders for line in order.lines).most_common(limit)
''',
}

# (kind of question, question, the function that answers it)
QUESTIONS = [
    ("name", "Cart.add_item", "Cart.add_item"),
    ("name", "authenticate", "authenticate"),
    ("name", "with_retries", "with_retries"),
    ("exact text", '"coupon has expired"', "apply_coupon"),
    ("exact text", "signature mismatch", "handle_event"),
    ("shared words", "how is a password hashed", "hash_password"),
    ("shared words", "where are orders exported", "export_orders"),
    ("shared words", "reserving stock for a product", "reserve_stock"),
    ("shared words", "refunding a payment", "refund_payment"),
    ("shared words", "merging the guest cart", "merge_guest_cart"),
    ("only in the body", "exponential backoff between attempts", "with_retries"),
    ("only in the body", "writing csv rows", "export_orders"),
    ("only in the body", "what a visitor picked before signing in", "merge_guest_cart"),
    ("only in the body", "expiry of session tokens in redis", "SessionStore.create"),
    ("synonyms", "log out a user", "SessionStore.revoke"),
    ("synonyms", "discount code calculation", "apply_coupon"),
    ("synonyms", "throttle too many calls", "RateLimiter.allow"),
    ("synonyms", "give the customer their money back", "refund_payment"),
    ("synonyms", "most popular items", "best_sellers"),
]

SAME_MEANING = [
    {"log", "out", "revoke", "sessions", "session"},
    {"discount", "code", "coupon", "pricing"},
    {"throttle", "many", "rate", "limiter", "allow"},
    {"money", "back", "refund", "payment", "payments"},
    {"popular", "most", "best", "sellers"},
    {"retries", "attempts", "backoff"},
    {"csv", "rows", "export", "reports"},
    {"visitor", "guest"},
    {"items", "item", "product"},
]


def _embed_one(text: str) -> list[float]:
    vector = [0.001] * EMBEDDING_DIMENSIONS
    plain = re.sub(r"(?<=[a-z])(?=[A-Z])", " ", text.replace("Function:", "").replace("File:", ""))
    words = set(re.findall(r"[a-z]+", plain.lower()))
    features = word_stems(text) | {
        f"meaning {index}" for index, group in enumerate(SAME_MEANING) if words & group
    }
    for feature in features - {"file"}:
        position = int(hashlib.sha256(feature.encode()).hexdigest(), 16) % EMBEDDING_DIMENSIONS
        vector[position] += 1.0
    return vector


async def _embed(texts: list[str]) -> list[list[float]]:
    return [_embed_one(text) for text in texts]


async def _ranks(repo_name: str, by_meaning: bool) -> list[int | None]:
    """Return the place of each question's answer among what was found."""

    ranks: list[int | None] = []
    for _, question, answer in QUESTIONS:
        queries, terms = parse_queries([question])
        search = Search(repo_name, queries, terms, path=None, include_tests=False)
        await find_candidates(search, _embed if by_meaning else None)
        await rank_by_calls(search)
        names = [candidate.name for candidate in search.ranked(0)]
        ranks.append(names.index(answer) + 1 if answer in names else None)
    return ranks


def _found(ranks: list[int | None], kind: str, within: int) -> int:
    return sum(
        rank is not None and rank <= within
        for (question_kind, _, _), rank in zip(QUESTIONS, ranks, strict=True)
        if question_kind == kind
    )


@asynccontextmanager
async def _stored_shop() -> AsyncIterator[str]:
    """Ingest the shop in the current mode and yield its repository name."""

    repo_name = f"integration/comparison-{uuid4().hex}"
    parser = CodeParser()
    files = [
        identify_parsed_source(
            await parser.parse_file(path, source.encode()), repository=repo_name, file_path=path
        )
        for path, source in FILES.items()
    ]
    try:
        await initialize_database()
        with (
            patch("app.ingestion.graph_ingestion.generate_embeddings", new=_embed),
            patch("app.ingestion.graph_ingestion.run_leiden_clustering", new=AsyncMock()),
            patch("app.ingestion.graph_ingestion.label_and_store_communities", new=AsyncMock()),
        ):
            await rebuild_repository_graph(files, repo_name, total_repo_tokens=1)
        yield repo_name
    finally:
        try:
            await delete_repository_graph(repo_name)
        finally:
            await close_neo4j_driver()


def test_default_search_keeps_up_except_for_synonyms(
    live_neo4j: Driver, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def compare() -> tuple[list[int | None], list[int | None]]:
        results = []
        for by_meaning in (False, True):
            monkeypatch.setattr(settings, "ENABLE_PAID_API", by_meaning)
            async with _stored_shop() as repo_name:
                results.append(await _ranks(repo_name, by_meaning))
        return results[0], results[1]

    by_words, by_meaning = asyncio.run(compare())

    print(f"\n{'rank by words':>14} {'by meaning':>11}  question")
    for (kind, question, _), words, meaning in zip(QUESTIONS, by_words, by_meaning, strict=True):
        print(f"{words or '-':>14} {meaning or '-':>11}  [{kind}] {question}")
    for kind in dict.fromkeys(question[0] for question in QUESTIONS):
        total = sum(question[0] == kind for question in QUESTIONS)
        print(
            f"{kind}: first {_found(by_words, kind, 1)} vs {_found(by_meaning, kind, 1)}, "
            f"in the first three {_found(by_words, kind, 3)} vs {_found(by_meaning, kind, 3)}, "
            f"of {total}"
        )

    for kind in ("name", "exact text"):
        total = sum(question[0] == kind for question in QUESTIONS)
        assert _found(by_words, kind, 1) == _found(by_meaning, kind, 1) == total
    for kind in ("shared words", "only in the body"):
        assert _found(by_words, kind, 3) >= _found(by_meaning, kind, 3)


def test_guessed_identifiers_in_the_same_search_recover_synonyms(live_neo4j: Driver) -> None:
    """Send guesses as clients are told to; some of them are not in the code."""

    guesses = {
        "log out a user": ["logout", "sign_out", "revoke", "session"],
        "discount code calculation": ["discount", "coupon", "promo_code", "voucher"],
        "throttle too many calls": ["throttle", "rate_limit", "RateLimiter", "quota"],
        "give the customer their money back": ["refund", "reimburse", "chargeback"],
        "most popular items": ["popular", "top_products", "best_sellers", "trending"],
    }
    answers = {question: answer for kind, question, answer in QUESTIONS if kind == "synonyms"}
    assert guesses.keys() == answers.keys()

    async def search() -> None:
        async with _stored_shop() as repo_name:
            for question, answer in answers.items():
                alone, expanded = SourceReading(), SourceReading()
                await search_code(repo_name, [question], alone)
                await search_code(repo_name, [question, *guesses[question]], expanded)
                assert answer not in [opened.name for opened in alone.definitions]
                assert answer in [opened.name for opened in expanded.definitions], question

    asyncio.run(search())
