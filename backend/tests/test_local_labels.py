"""Community labels that come from the code alone."""

import random

from app.communities.local_labels import CommunityMember as Member
from app.communities.local_labels import label_communities


def test_a_community_is_named_after_what_most_of_it_shares() -> None:
    communities = {
        1: [Member("Cart.add", "shop/cart.py", 0), Member("Cart.total", "shop/cart.py", 3),
            Member("helper", "shop/util.py", 1)],
        2: [Member("load", "src/api/__init__.py", 0), Member("save", "src/api/__init__.py", 0)],
        3: [Member("a", "web/routes/a.py", 0), Member("b", "web/routes/b.py", 1),
            Member("c", "web/routes/c.py", 0), Member("d", "lib/d.py", 0)],
        4: [Member("x", "one/x.py", 0), Member("y", "two/y.py", 0)],
    }

    labels = {label["id"]: label for label in label_communities(communities)}

    assert [labels[key]["name"] for key in (1, 2, 3, 4)] == [
        "Cart (shop/cart)", "src/api", "web/routes", "one/x + two/y",
    ]
    assert labels[1]["description"] == (
        "3 functions in shop/cart.py, shop/util.py. Most called: Cart.total, helper."
    )
    assert labels[2]["description"] == "2 functions in src/api/__init__.py. Includes: load, save."
    assert labels[3]["description"].startswith(
        "4 functions in lib/d.py, web/routes/a.py, web/routes/b.py and 1 more file."
    )


def test_labels_are_distinct_and_do_not_depend_on_ids_or_order() -> None:
    groups = [
        [Member(f"{prefix}_{index}", "app/big.py", index) for index in range(4)]
        for prefix in ("read", "write")
    ] + [[Member("read_3", "app/big.py", 9), Member("zed", "app/big.py", 0)]]

    first = label_communities(dict(enumerate(groups)))
    shuffled = [random.Random(1).sample(group, len(group)) for group in reversed(groups)]
    second = label_communities({10 + index: group for index, group in enumerate(shuffled)})

    names = [label["name"] for label in first]
    assert names == ["app/big: read_3", "app/big: write_3", "app/big: read_3 (2)"]
    strip = [(label["name"], label["description"]) for label in first]
    assert strip == [(label["name"], label["description"]) for label in reversed(second)]


def test_labels_are_bounded() -> None:
    (label,) = label_communities({1: [Member("n" * 900, f"{'d' * 300}/{'f' * 300}.py", 1)]})

    assert len(label["name"]) == 120 and len(label["description"]) == 500


def test_no_communities_need_no_labels() -> None:
    assert label_communities({}) == []
