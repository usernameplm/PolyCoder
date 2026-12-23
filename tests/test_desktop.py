import json
import os
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from desktop_api.files import LIMIT
from desktop_api.server import create_app

API = "/desktop/v1"
BEFORE = "def page(items, limit):\n    return items[:limit]\n"


@pytest.fixture
def desk(tmp_path):
    path = tmp_path / "src" / "page.py"
    path.parent.mkdir()
    path.write_bytes(BEFORE.encode())
    token = uuid4().hex
    with TestClient(create_app(tmp_path, token), base_url="http://127.0.0.1") as c:
        assert c.get(API + "/workspace").status_code == 401
        c.headers["Authorization"] = "Bearer " + token
        entry = c.get(API + "/workspace").json()["files"][0]
        file = c.get(API + "/files/" + entry["file_id"]).json()
        body = {
            "request_id": str(uuid4()),
            "session_id": str(uuid4()),
            "file_id": file["file_id"],
            "base_version": file["version"],
            "question": "限制页大小",
        }
        yield c, path, body


def review(c, body):
    url = API + "/runs/" + body["request_id"]
    assert c.post(API + "/runs", json=body).status_code == 202
    assert c.post(API + "/runs", json=body).status_code == 202
    assert len(c.get(API + "/runs").json()) == 1
    assert c.post(API + "/runs", json={**body, "question": "其他任务"}).status_code == 409
    stream = c.get(url + "/events")
    frames = [json.loads(s[6:]) for s in stream.text.splitlines() if s.startswith("data: ")]
    seqs = [s["seq"] for s in frames]
    assert seqs == sorted(set(seqs))
    last = frames[-1]
    assert last["status"] == "review" and "min(limit, 100)" in last["proposal"]["after"]
    assert c.get(url + "/events", headers={"Last-Event-ID": str(last["seq"])}).text == ""
    return url + "/decision", last["proposal"]["proposal_version"]


def test_accept_then_undo(desk):
    c, path, body = desk
    url, digest = review(c, body)
    assert path.read_bytes() == BEFORE.encode()
    assert c.post(url, json={"action": "accept", "proposal_version": "stale"}).status_code == 409
    for action, state in [("accept", "applied"), ("accept", "applied"), ("undo", "undone")]:
        result = c.post(url, json={"action": action, "proposal_version": digest}).json()
        assert result["status"] == state
        expected = BEFORE if action == "undo" else result["proposal"]["after"]
        assert path.read_bytes() == expected.encode()


def test_conflict_and_reject_keep_other_edits(desk):
    c, path, body = desk
    url, digest = review(c, body)
    path.write_bytes(b"# external\n")
    assert c.post(url, json={"action": "accept", "proposal_version": digest}).status_code == 409
    assert c.post(url, json={"action": "reject", "proposal_version": digest}).json()["status"] == "rejected"
    assert path.read_bytes() == b"# external\n"


def test_cancel_and_unknown_file(desk):
    c, path, body = desk
    assert c.get(API + "/files/unknown").status_code == 404
    c.post(API + "/runs", json=body)
    url = API + "/runs/" + body["request_id"]
    assert c.post(url + "/cancel").json()["status"] == "cancelled"
    cancelled = c.get(url).json()
    assert cancelled["proposal"] is None
    assert all(t["state"] not in {"pending", "started"} for t in cancelled["tasks"])
    assert c.post(url + "/cancel").json() == cancelled
    assert path.read_bytes() == BEFORE.encode()


def test_save_requires_current_version(desk):
    c, path, body = desk
    url = API + "/files/" + body["file_id"]
    edit = {"content": "# edited\n", "base_version": body["base_version"]}
    assert c.put(url, json=edit).status_code == 200
    assert c.put(url, json=edit).status_code == 409
    assert path.read_bytes() == b"# edited\n"


def test_undo_wont_overwrite_later_edit(desk):
    c, path, body = desk
    url, digest = review(c, body)
    assert c.post(url, json={"action": "accept", "proposal_version": digest}).is_success
    path.write_bytes(b"# changed after approval\n")
    assert c.post(url, json={"action": "undo", "proposal_version": digest}).status_code == 409
    assert c.post(url, json={"action": "reject", "proposal_version": digest}).status_code == 409
    assert path.read_bytes() == b"# changed after approval\n"


def test_unknown_cursor_and_second_run_do_not_start_another_task(desk):
    c, _, body = desk
    runs = API + "/runs"
    c.post(runs, json=body)
    url = runs + "/" + body["request_id"]
    assert c.get(url + "/events", headers={"Last-Event-ID": "99999"}).status_code == 409
    assert c.post(runs, json={**body, "request_id": str(uuid4())}).status_code == 409
    first = c.get(url).json()
    frames = c.get(url + "/events", headers={"Last-Event-ID": str(first["seq"])}).text
    updates = [json.loads(s[6:]) for s in frames.splitlines() if s.startswith("data: ")]
    assert all(s["seq"] > first["seq"] for s in updates)
    assert updates[-1]["status"] == "review"
    assert len(c.get(runs).json()) == 1


@pytest.mark.parametrize(
    "data, status",
    [
        (b"\x00", 422),
        (b"\xff", 422),
        (b"\xef\xbb\xbfhello", 422),
        (b"a\r\n", 422),
        (b"a" * (LIMIT + 1), 413),
    ],
)
def test_reject_unsupported_disk_formats(desk, data, status):
    c, path, body = desk
    path.write_bytes(data)
    assert c.get(API + "/files/" + body["file_id"]).status_code == status
    assert c.post(API + "/runs", json=body).status_code == status
    assert path.read_bytes() == data


def test_allowlist_and_link_replacement(tmp_path):
    project = tmp_path / "project"
    src = project / "src"
    src.mkdir(parents=True)
    selected = src / "visible.py"
    selected.write_text("print(1)")
    hidden = tmp_path / "other.py"
    hidden.write_text("not part of the project")
    try:
        (src / "pointer.py").symlink_to(hidden)
        os.link(hidden, src / "alias.py")
    except OSError:
        pytest.skip("当前文件系统不支持创建链接")
    (src / ".env.json").touch()
    (src / "binary.bin").touch()
    key = uuid4().hex
    with TestClient(create_app(project, key), base_url="http://127.0.0.1") as c:
        c.headers["Authorization"] = "Bearer " + key
        files = c.get(API + "/workspace").json()["files"]
        assert [f["path"] for f in files] == ["src/visible.py"]
        url = API + "/files/" + files[0]["file_id"]
        base = c.get(url).json()["version"]
        selected.unlink()
        selected.symlink_to(hidden)
        assert c.get(url).status_code == 409
        assert c.put(url, json={"base_version": base, "content": "no"}).status_code == 409
        assert hidden.read_text() == "not part of the project"


def test_live_request_requires_file_consent(tmp_path):
    (tmp_path / "src").mkdir()
    (tmp_path / "src/test.py").write_text("pass")
    token = uuid4().hex
    with TestClient(create_app(tmp_path, token, "live"), base_url="http://127.0.0.1") as c:
        c.headers["Authorization"] = "Bearer " + token
        key = c.get(API + "/workspace").json()["files"][0]["file_id"]
        body = {
            "file_id": key,
            "base_version": c.get(API + "/files/" + key).json()["version"],
            "request_id": str(uuid4()),
            "session_id": str(uuid4()),
            "question": "审查",
        }
        assert c.post(API + "/runs", json=body).status_code == 403
        assert c.get(API + "/runs").json() == []
