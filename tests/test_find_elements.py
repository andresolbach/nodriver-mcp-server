"""The targeted reader shares the snapshot identity and publishes only shown matches."""

import asyncio
import re
from types import SimpleNamespace

import pytest

from nodriver_mcp import server


def _node(node_id, role, name="", children=(), *, ignored=False, disabled=False):
    return SimpleNamespace(
        node_id=str(node_id), backend_dom_node_id=node_id, frame_id="",
        role=SimpleNamespace(value=role), name=SimpleNamespace(value=name), value=None,
        child_ids=[str(i) for i in children], ignored=ignored,
        properties=[SimpleNamespace(name="disabled", value=SimpleNamespace(value=True))]
        if disabled else [],
    )


@pytest.fixture
def page(monkeypatch):
    tab = SimpleNamespace(target=SimpleNamespace(target_id="main"))
    nodes = [
        _node(1, "RootWebArea", children=[2, 5, 6, 8, 11]),
        _node(2, "dialog", "Delivery", [3]), _node(3, "button", "Save changes", [4]),
        _node(4, "StaticText", "Save changes"), _node(5, "heading", "Invoice"),
        _node(6, "button", "Save changes", disabled=True), _node(8, "button", "Secret", ignored=True),
        _node(11, "Iframe", "Comments", [12]), _node(12, "link", "Reply"),
    ]

    async def get_tree(_tab, include_frames):
        chosen = nodes if include_frames else [n for n in nodes if n.node_id != "12"]
        return server._AXTree(
            {n.node_id: n for n in chosen}, {n.node_id: n.child_ids for n in chosen},
            ["1"], {n.node_id: "frame" if n.node_id == "12" else "document" for n in chosen},
            set() if include_frames else {"frame"},
        )

    async def get_tab():
        return tab

    async def frame_list(_tab):
        return [{"loader_id": "document"}, {"loader_id": "frame"}]

    monkeypatch.setattr(server, "_active_tab", get_tab)
    monkeypatch.setattr(server, "_frame_list", frame_list)
    monkeypatch.setattr(server, "_read_ax_tree", get_tree)
    monkeypatch.setattr(server, "_uid_to_element", {})
    monkeypatch.setattr(server, "_unique_id_to_mcp_id", {})
    return tab


def test_matches_use_accessible_names_and_bounded_context(page):
    result = asyncio.run(server.find_elements(name="SAVE  changes"))
    assert result.splitlines()[0] == "2 matches"
    assert 'button "Save changes" in dialog "Delivery"' in result
    assert 'button "Save changes" [disabled] in heading "Invoice"' in result
    assert "StaticText" not in result
    assert asyncio.run(server.find_elements(role="button", name="save")) == "0 matches"
    assert "1 match" == asyncio.run(server.find_elements(role="StaticText", name="save", exact=False)).splitlines()[0]
    assert asyncio.run(server.find_elements(role="button", name="Secret")) == "0 matches"


def test_result_limit_preserves_previously_returned_ids_and_hides_unshown_ones(page):
    first = asyncio.run(server.find_elements(role="button", limit=1))
    assert "2 matches (showing 1" in first
    uid = re.search(r"uid=(\S+)", first)[1]
    assert set(server._uid_to_element) == {uid}
    assert asyncio.run(server._checked_backend_id(page, uid)) == 3
    frame = asyncio.run(server.find_elements(role="link"))
    frame_uid = re.search(r"uid=(\S+)", frame)[1]
    assert 'in iframe "Comments"' in frame
    assert set(server._uid_to_element) == {uid, frame_uid}
    assert frame_uid not in asyncio.run(server.find_elements(role="link", include_frames=False))
    assert asyncio.run(server._checked_backend_id(page, frame_uid)) == 12
    assert frame_uid in asyncio.run(server.find_elements(role="link"))


def test_another_tab_or_document_cannot_reuse_a_backend_node_id(page, monkeypatch):
    result = asyncio.run(server.find_elements(role="button", limit=1))
    uid = re.search(r"uid=(\S+)", result)[1]
    other_tab = SimpleNamespace(target=SimpleNamespace(target_id="other"))
    with pytest.raises(ValueError, match="Unknown uid"):
        asyncio.run(server._checked_backend_id(other_tab, uid))

    async def navigated(_tab):
        return [{"loader_id": "a new document"}]

    monkeypatch.setattr(server, "_frame_list", navigated)
    with pytest.raises(ValueError, match="Unknown uid"):
        asyncio.run(server._checked_backend_id(page, uid))


def test_empty_search_never_reads_the_page(monkeypatch):
    async def no_tab():
        pytest.fail("unfiltered search should fail before touching Chrome")

    monkeypatch.setattr(server, "_active_tab", no_tab)
    with pytest.raises(server.ToolFailure, match="Supply a role"):
        asyncio.run(server.find_elements(name="   "))


@pytest.mark.parametrize("target,loader", [("", "document"), ("main", "")])
def test_unverified_document_stays_readable_but_has_no_actionable_uids(page, monkeypatch, target, loader):
    page.target.target_id = target
    read_tree = server._read_ax_tree

    async def unverified_tree(tab, include_frames):
        tree = await read_tree(tab, include_frames)
        return tree._replace(loaders=dict.fromkeys(tree.nodes, loader))

    monkeypatch.setattr(server, "_read_ax_tree", unverified_tree)
    with pytest.raises(server.ToolFailure, match="Could not verify"):
        asyncio.run(server.find_elements(role="button"))
    snapshot = asyncio.run(server.take_snapshot())
    assert 'button "Save changes"' in snapshot
    assert "uid=" not in snapshot
    assert not server._uid_to_element
    server._uid_to_element["old"] = server._ElementRef(target, loader, 3)
    with pytest.raises(ValueError, match="Unknown uid"):
        asyncio.run(server._checked_backend_id(page, "old"))


def test_snapshot_keeps_previously_shown_text_and_skipped_frame_uids(page):
    fresh = asyncio.run(server.take_snapshot(include_frames=False))
    assert "StaticText" not in fresh
    assert 4 not in [ref.backend for ref in server._uid_to_element.values()]

    found = asyncio.run(server.find_elements(role="StaticText", name="Save changes"))
    text_uid = re.search(r"uid=(\S+)", found)[1]
    found = asyncio.run(server.find_elements(role="link", name="Reply"))
    frame_uid = re.search(r"uid=(\S+)", found)[1]
    compact = asyncio.run(server.take_snapshot(include_frames=False))
    assert f"uid={text_uid} " not in compact
    assert f"uid={frame_uid} " not in compact
    assert asyncio.run(server._checked_backend_id(page, text_uid)) == 4
    assert asyncio.run(server._checked_backend_id(page, frame_uid)) == 12
