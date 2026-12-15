"""List mutations for commissioner ↔ invited-group relationships — no commissioner invite imports."""

from typing import Iterable, Optional

from app.repositories import ListsRepository as listsRepository


def strip_invited_from_commissionables_list(
    commissioner_group_id: str,
    invited_group_id: str,
    initiating_user_uid: Optional[str] = None,
) -> None:
    """Strip `invited_group_id` from every «Comisionables» list belonging to `commissioner_group_id`."""
    docs: Iterable[dict] = listsRepository.find(
        {"group_id": commissioner_group_id, "name": "Comisionables"},
    )
    for doc in docs:
        cid = str(doc["_id"])
        listsRepository.remove_group_from_list(cid, invited_group_id)


def strip_commissioner_from_all_comisionistas_lists(
    invited_group_id: str,
    commissioner_group_id: str,
) -> None:
    docs: Iterable[dict] = listsRepository.find(
        {"group_id": invited_group_id, "name": "Comisionistas"},
    )
    for doc in docs:
        cid = str(doc["_id"])
        listsRepository.remove_group_from_list(cid, commissioner_group_id)
