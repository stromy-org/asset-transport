"""delete_item and move_item: change an existing item only when it is unchanged.

The properties under test are the refusals: an off-allowlist target never reaches
Graph, a stale eTag changes nothing, a name clash changes nothing, and every write
carries If-Match with the previewed eTag.
"""

from __future__ import annotations

import json
from urllib import parse as urllib_parse

import pytest

from stromy_asset_transport import delivery as O

SITE = "stromy.sharepoint.com:/sites/ai4comms-collab"


def _target(**kw: object) -> O.SharePointTarget:
    params: dict[str, object] = {"site_id": SITE, "drive_id": "drive-1", "base_path": "Space", "link_mode": "webUrl"}
    params.update(kw)
    return O.SharePointTarget(**params)  # pyright: ignore[reportArgumentType]


@pytest.fixture(autouse=True)
def _graph_env(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("RENDER_SHAREPOINT_ALLOWED_SITES", SITE)
    monkeypatch.setattr(O, "_graph_token", lambda: "fake-token")
    monkeypatch.setattr(O, "_sleep", lambda _seconds: None)


class FakeGraph:
    """Items by path under the drive root; records every call with its If-Match."""

    def __init__(self) -> None:
        self.items: dict[str, dict[str, object]] = {}
        self.calls: list[tuple[str, str, str | None, dict[str, object] | None]] = []

    def add(self, path: str, *, folder: bool = False, etag: str = '"e,1"', by_app: bool = False) -> None:
        self.items[path] = {
            "id": f"id-{len(self.items) + 1}",
            "name": path.rsplit("/", 1)[-1],
            "eTag": etag,
            "lastModifiedDateTime": "2026-12-10T10:00:00Z",
            "lastModifiedBy": (
                {"application": {"displayName": "svc", "id": "app-1"}, "user": {"displayName": "SharePoint App"}}
                if by_app
                else {"user": {"displayName": "Zach", "id": "user-1", "email": "z@example.com"}}
            ),
            **({"folder": {"childCount": 3}} if folder else {"file": {}, "size": 12}),
        }

    def writes(self) -> list[tuple[str, str, str | None, dict[str, object] | None]]:
        return [c for c in self.calls if c[0] != "GET"]

    def __call__(
        self,
        url: str,
        *,
        token: str,
        method: str = "GET",
        data: bytes | None = None,
        content_type: str | None = None,
        if_match: str | None = None,
        timeout: float | None = None,
    ) -> O.GraphResponse:
        decoded = urllib_parse.unquote(url)
        body = json.loads(data) if data else None
        self.calls.append((method, decoded, if_match, body))
        prefix = f"{O._GRAPH_BASE}/drives/drive-1/"
        rest = decoded[len(prefix) :]
        if method == "GET" and rest.startswith("root:/"):
            path = rest[len("root:/") :]
            if path in self.items:
                return O.GraphResponse(200, {}, json.dumps(self.items[path]).encode())
            return O.GraphResponse(404, {}, b"")
        if rest.startswith("items/"):
            item_id = rest[len("items/") :]
            path = next(p for p, v in self.items.items() if v["id"] == item_id)
            current = self.items[path]
            if if_match != current["eTag"]:
                return O.GraphResponse(412, {}, b"")
            if method == "DELETE":
                del self.items[path]
                return O.GraphResponse(204, {}, b"")
            if method == "PATCH":
                assert body is not None
                new_name = str(body.get("name") or current["name"])
                parent = path.rsplit("/", 1)[0]
                ref = body.get("parentReference")
                if isinstance(ref, dict):
                    parent = next(p for p, v in self.items.items() if v["id"] == ref["id"])
                dest = f"{parent}/{new_name}"
                if dest in self.items and dest != path:
                    return O.GraphResponse(409, {}, b"")
                moved = dict(current, name=new_name, eTag='"e,2"')
                del self.items[path]
                self.items[dest] = moved
                return O.GraphResponse(200, {}, json.dumps(moved).encode())
        raise AssertionError(f"unexpected call {method} {decoded}")


@pytest.fixture
def graph(monkeypatch: pytest.MonkeyPatch) -> FakeGraph:
    fake = FakeGraph()
    monkeypatch.setattr(O, "_graph_call", fake)
    return fake


def test_delete_sends_one_conditional_delete(graph: FakeGraph) -> None:
    graph.add("Space/A/report.pdf")
    before = O.delete_item(O.SharePointFileRef.of(_target(), "A", "report.pdf"), expected_etag='"e,1"')
    assert before.name == "report.pdf"
    assert before.last_modified_by_app is False
    writes = graph.writes()
    assert len(writes) == 1
    assert writes[0][0] == "DELETE"
    assert writes[0][2] == '"e,1"'
    assert "Space/A/report.pdf" not in graph.items


def test_delete_of_a_changed_item_changes_nothing(graph: FakeGraph) -> None:
    graph.add("Space/A/report.pdf", etag='"e,7"')
    with pytest.raises(O.ItemChanged):
        O.delete_item(O.SharePointFileRef.of(_target(), "A", "report.pdf"), expected_etag='"e,1"')
    assert graph.writes() == []
    assert "Space/A/report.pdf" in graph.items


def test_delete_that_loses_the_race_changes_nothing(graph: FakeGraph, monkeypatch: pytest.MonkeyPatch) -> None:
    graph.add("Space/A/report.pdf")
    real = graph.__call__

    def racing(url: str, **kw: object) -> O.GraphResponse:
        if kw.get("method") == "DELETE":
            graph.items["Space/A/report.pdf"]["eTag"] = '"e,2"'
        return real(url, **kw)  # pyright: ignore[reportArgumentType]

    monkeypatch.setattr(O, "_graph_call", racing)
    with pytest.raises(O.ItemChanged):
        O.delete_item(O.SharePointFileRef.of(_target(), "A", "report.pdf"), expected_etag='"e,1"')
    assert "Space/A/report.pdf" in graph.items


def test_delete_of_a_missing_item_is_typed(graph: FakeGraph) -> None:
    with pytest.raises(O.FileNotFound):
        O.delete_item(O.SharePointFileRef.of(_target(), "A", "gone.pdf"), expected_etag='"e,1"')


def test_off_allowlist_target_never_reaches_graph(graph: FakeGraph) -> None:
    ref = O.SharePointFileRef.of(_target(site_id="stromy.sharepoint.com:/sites/other"), "A", "x.pdf")
    with pytest.raises(O.TargetNotAllowed):
        O.delete_item(ref, expected_etag='"e,1"')
    with pytest.raises(O.TargetNotAllowed):
        O.move_item(ref, expected_etag='"e,1"', new_name="y.pdf")
    assert graph.calls == []


def test_folder_preview_fields(graph: FakeGraph) -> None:
    graph.add("Space/A", folder=True, by_app=True)
    info = O.get_file_metadata(O.SharePointFileRef.of(_target(), "A"))
    assert info.is_folder
    assert info.child_count == 3
    assert info.last_modified_by_app is True


def test_rename_sends_one_conditional_patch(graph: FakeGraph) -> None:
    graph.add("Space/A/old.docx")
    moved = O.move_item(O.SharePointFileRef.of(_target(), "A", "old.docx"), expected_etag='"e,1"', new_name="new.docx")
    assert moved.name == "new.docx"
    writes = graph.writes()
    assert [w[0] for w in writes] == ["PATCH"]
    assert writes[0][2] == '"e,1"'
    assert writes[0][3] == {"@microsoft.graph.conflictBehavior": "fail", "name": "new.docx"}


def test_move_to_another_folder(graph: FakeGraph) -> None:
    graph.add("Space/A/plan.xlsx")
    graph.add("Space/B", folder=True)
    O.move_item(O.SharePointFileRef.of(_target(), "A", "plan.xlsx"), expected_etag='"e,1"', new_parent=["B"])
    assert "Space/B/plan.xlsx" in graph.items


def test_move_onto_an_existing_name_changes_nothing(graph: FakeGraph) -> None:
    graph.add("Space/A/plan.xlsx")
    graph.add("Space/A/taken.xlsx")
    with pytest.raises(O.NameTaken):
        O.move_item(O.SharePointFileRef.of(_target(), "A", "plan.xlsx"), expected_etag='"e,1"', new_name="taken.xlsx")
    assert "Space/A/plan.xlsx" in graph.items


def test_move_of_a_changed_item_changes_nothing(graph: FakeGraph) -> None:
    graph.add("Space/A/plan.xlsx", etag='"e,4"')
    with pytest.raises(O.ItemChanged):
        O.move_item(O.SharePointFileRef.of(_target(), "A", "plan.xlsx"), expected_etag='"e,1"', new_name="x.xlsx")
    assert graph.writes() == []


def test_move_to_a_missing_folder_is_typed(graph: FakeGraph) -> None:
    graph.add("Space/A/plan.xlsx")
    with pytest.raises(O.FileNotFound):
        O.move_item(O.SharePointFileRef.of(_target(), "A", "plan.xlsx"), expected_etag='"e,1"', new_parent=["Nope"])
    assert graph.writes() == []


@pytest.mark.parametrize("bad", ["..", "a/b", ""])
def test_unsafe_new_name_is_refused_before_graph(graph: FakeGraph, bad: str) -> None:
    graph.add("Space/A/plan.xlsx")
    with pytest.raises(O.UnsafePath):
        O.move_item(O.SharePointFileRef.of(_target(), "A", "plan.xlsx"), expected_etag='"e,1"', new_name=bad)
    assert graph.calls == []


def test_missing_etag_or_destination_is_refused() -> None:
    ref = O.SharePointFileRef.of(_target(), "A", "plan.xlsx")
    with pytest.raises(ValueError):
        O.delete_item(ref, expected_etag="")
    with pytest.raises(ValueError):
        O.move_item(ref, expected_etag='"e,1"')
