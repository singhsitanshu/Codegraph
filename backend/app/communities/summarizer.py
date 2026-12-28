"""Architectural labels for Leiden communities.

Labels come from the stored code itself, or from a model when paid APIs are
enabled.
"""

import asyncio
import json
import logging
from functools import lru_cache
from typing import Any

from openai import AsyncOpenAI
from pydantic import BaseModel, Field, create_model, field_validator

from app.communities.local_labels import CommunityMember, label_communities
from app.communities.store import (
    fetch_community_members,
    fetch_community_samples,
    replace_communities,
)
from app.config import settings
from app.paid_api import require_paid_api


logger = logging.getLogger(__name__)
COMMUNITY_LABEL_MODEL = "gpt-4o-mini"
MAX_CONCURRENT_COMMUNITY_LABELS = 4
COMMUNITY_LABEL_BATCH_SIZE = 8
MIN_LABELED_COMMUNITY_SIZE = 3
UNGROUPED_COMMUNITY_ID = -1
UNGROUPED_COMMUNITY_NAME = "Ungrouped"
UNGROUPED_COMMUNITY_DESCRIPTION = (
    f"Functions whose detected community had fewer than "
    f"{MIN_LABELED_COMMUNITY_SIZE} members; they do not form a subsystem."
)
COMMUNITY_LABEL_SYSTEM_PROMPT = (
    "You are a senior software architect analyzing code clusters. Given a "
    "list of function names and file paths from a code repository module, "
    "infer the architectural purpose of this cluster. Return a concise module "
    "name and a one-sentence description."
)


class CommunityLabel(BaseModel):
    """Structured architectural summary returned by the labeling model."""

    name: str = Field(min_length=1, max_length=120)
    description: str = Field(min_length=1, max_length=500)

    @field_validator("name", "description")
    @classmethod
    def strip_text(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("community labels must not be blank")
        return stripped


@lru_cache(maxsize=1)
def _create_community_label_client(api_key: str) -> AsyncOpenAI:
    return AsyncOpenAI(api_key=api_key)


def _get_community_label_client() -> AsyncOpenAI:
    require_paid_api("Labeling communities with a model")
    api_key = settings.OPENAI_API_KEY.strip()
    if not api_key:
        raise RuntimeError("OPENAI_API_KEY is required to label communities")
    return _create_community_label_client(api_key)


def _string_list(value: object) -> list[str]:
    if not isinstance(value, list):
        return []
    return [item for item in value if isinstance(item, str) and item]


def _community_size(record: dict[str, Any]) -> int:
    size = record.get("function_count")
    if isinstance(size, int) and not isinstance(size, bool):
        return size
    return len(_string_list(record.get("func_names")))


async def _generate_community_labels(
    records: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    # Required schema keys bind each result to its input. Asking the model to
    # repeat ids in a list allowed omitted/duplicate ids despite valid JSON.
    response_type = create_model(
        "CommunityLabels",
        **{f"community_{record['comm_id']}": (CommunityLabel, ...) for record in records},
    )
    completion = await _get_community_label_client().beta.chat.completions.parse(
        model=COMMUNITY_LABEL_MODEL,
        temperature=0.2,
        messages=[
            {
                "role": "system",
                "content": COMMUNITY_LABEL_SYSTEM_PROMPT +
                " Label each community independently under its supplied key.",
            },
            {
                "role": "user",
                "content": json.dumps(
                    [
                        {
                            "key": f"community_{record['comm_id']}",
                            "file_paths": _string_list(record.get("file_paths")),
                            "function_names": _string_list(record.get("func_names")),
                        }
                        for record in records
                    ]
                ),
            },
        ],
        response_format=response_type,
    )
    message = completion.choices[0].message
    if message.parsed is None:
        refusal = message.refusal or "model returned no structured label"
        raise RuntimeError(f"Unable to label community: {refusal}")
    labels = []
    for record in records:
        label = getattr(message.parsed, f"community_{record['comm_id']}", None)
        if not isinstance(label, CommunityLabel):
            raise RuntimeError("Community label response is missing a required key")
        labels.append({"id": record["comm_id"], **label.model_dump()})
    return labels


async def _label_with_model(model_records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Label communities in bounded batches; one failure cancels the rest."""

    batches = [
        model_records[offset:offset + COMMUNITY_LABEL_BATCH_SIZE]
        for offset in range(0, len(model_records), COMMUNITY_LABEL_BATCH_SIZE)
    ]
    labels_by_id: dict[int, dict[str, Any]] = {}
    for offset in range(0, len(batches), MAX_CONCURRENT_COMMUNITY_LABELS):
        tasks = [
            asyncio.create_task(_generate_community_labels(batch))
            for batch in batches[offset:offset + MAX_CONCURRENT_COMMUNITY_LABELS]
        ]
        try:
            for labels in await asyncio.gather(*tasks):
                labels_by_id.update({label["id"]: label for label in labels})
        finally:
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    return [labels_by_id[record["comm_id"]] for record in model_records]


def _group_members(functions: list[dict[str, Any]]) -> dict[int, list[CommunityMember]]:
    communities: dict[int, list[CommunityMember]] = {}
    for function in functions:
        communities.setdefault(function["comm_id"], []).append(
            CommunityMember(function["name"], function["file_path"], function["callers"])
        )
    return communities


async def label_and_store_communities(
    repo_name: str,
) -> list[dict[str, Any]]:
    """Generate and atomically persist labels for one repository's clusters."""

    # Tiny clusters carry no architectural signal, and a model would cost tokens
    # for each, so they are pooled into one unlabeled community.
    if settings.ENABLE_PAID_API:
        records = [
            record
            for record in await fetch_community_samples(repo_name)
            if isinstance(record.get("comm_id"), int)
        ]
        sizes = {record["comm_id"]: _community_size(record) for record in records}
        communities = await _label_with_model(
            [
                record
                for record in records
                if sizes[record["comm_id"]] >= MIN_LABELED_COMMUNITY_SIZE
            ]
        )
    else:
        members = _group_members(await fetch_community_members(repo_name))
        sizes = {community: len(functions) for community, functions in members.items()}
        communities = label_communities(
            {
                community: functions
                for community, functions in members.items()
                if sizes[community] >= MIN_LABELED_COMMUNITY_SIZE
            }
        )
    labeled_count = len(communities)
    small_community_ids = [
        community for community, size in sizes.items() if size < MIN_LABELED_COMMUNITY_SIZE
    ]
    if small_community_ids:
        communities.append(
            {
                "id": UNGROUPED_COMMUNITY_ID,
                "name": UNGROUPED_COMMUNITY_NAME,
                "description": UNGROUPED_COMMUNITY_DESCRIPTION,
            }
        )

    await replace_communities(
        repo_name,
        communities,
        ungrouped_community_ids=small_community_ids,
        ungrouped_id=UNGROUPED_COMMUNITY_ID,
    )

    logger.info(
        "Stored %d architectural community label(s) for %s with %s; "
        "%d community(ies) under %d functions grouped as %s",
        labeled_count,
        repo_name,
        COMMUNITY_LABEL_MODEL if settings.ENABLE_PAID_API else "names from the code",
        len(small_community_ids),
        MIN_LABELED_COMMUNITY_SIZE,
        UNGROUPED_COMMUNITY_NAME,
    )
    return communities
