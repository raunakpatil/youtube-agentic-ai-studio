"""Stale-state regressions for the pipeline runner (issue #8, points 1-2).

A failed or partial re-run must never leave the previous run's video,
thumbnail or script in state, where Upload could publish one run's media
under another run's script. Every pipeline stage is faked here, so the
tests need no network, LLM, TTS or rendering.
"""

import os
import sys
import types

import pytest

import config
import gui
from studio import runner, upload
from studio.state import state, stop_event

ALL_STEPS = ["research", "script", "images", "narration", "video"]

OLD_RESEARCH = {"video_title": "Old title", "topic": "old topic"}
NEW_RESEARCH = {"video_title": "New title", "topic": "new topic"}
OLD_SCRIPT = {
    "title": "Old title",
    "video_type": "normal",
    "sections": [{"id": 1, "heading": "Old", "narration": "Old narration."}],
}
NEW_SCRIPT = {
    "title": "New title",
    "video_type": "normal",
    "sections": [{"id": 1, "heading": "New", "narration": "New narration."}],
}


def _module(monkeypatch, name, **attrs):
    """Install a fake module (and its parent package) in sys.modules."""
    module = types.ModuleType(name)
    for attr, value in attrs.items():
        setattr(module, attr, value)
    monkeypatch.setitem(sys.modules, name, module)
    if "." in name:
        parent_name, _, child = name.rpartition(".")
        parent = sys.modules.get(parent_name)
        if parent is None:
            parent = _module(monkeypatch, parent_name)
        monkeypatch.setattr(parent, child, module, raising=False)
    return module


@pytest.fixture
def pipeline(tmp_path, monkeypatch):
    """Seed state and disk with a previous run; fake every stage.

    A test can replace a stage by assigning to the yielded namespace,
    e.g. pipeline.research = a callable that raises.
    """
    output_dir = tmp_path / "output"
    images_dir = tmp_path / "images"
    output_dir.mkdir()
    images_dir.mkdir()
    monkeypatch.setattr(config, "OUTPUT_DIR", str(output_dir))
    monkeypatch.setattr(config, "IMAGES_DIR", str(images_dir))
    monkeypatch.setattr(config, "MUSIC_ENABLED", False, raising=False)

    old_video = output_dir / "final_video.mp4"
    old_video.write_bytes(b"previous video")
    old_thumb = output_dir / "thumbnail.jpg"
    old_thumb.write_bytes(b"previous thumbnail")
    (output_dir / "narration.mp3").write_bytes(b"previous narration")

    saved_state = dict(state)
    stop_event.clear()
    state.update(
        topic="old topic",
        niche="old niche",
        video_type="normal",
        research=dict(OLD_RESEARCH),
        script=dict(OLD_SCRIPT),
        video_path=str(old_video),
        thumb_path=str(old_thumb),
        audio_path=str(output_dir / "narration.mp3"),
        description="Old description",
        stage="Done",
        running=False,
        uploading=False,
        done=True,
        error=None,
    )

    def write_file(path, data=b"fake"):
        with open(path, "wb") as fh:
            fh.write(data)
        return str(path)

    stages = types.SimpleNamespace(
        research=lambda *args, **kwargs: dict(NEW_RESEARCH),
        script=lambda *args, **kwargs: dict(NEW_SCRIPT),
        download_images=lambda *args, **kwargs: {},
        section_images=lambda *args, **kwargs: {},
        narration=lambda script, output: write_file(
            os.path.join(output, "narration.mp3"), b"new narration"
        ),
        music=lambda *args, **kwargs: kwargs.get("narration_path"),
        video=lambda script, audio, output, image_map, **kwargs: write_file(
            os.path.join(output, "final_video.mp4"), b"new video"
        ),
        thumbnail=lambda script, image_map, output: write_file(
            os.path.join(output, "thumbnail.jpg"), b"new thumbnail"
        ),
    )
    stages.output_dir = output_dir
    stages.old_video = str(old_video)
    stages.old_thumb = str(old_thumb)

    _module(
        monkeypatch, "agents.researcher",
        research_topic=lambda *a, **kw: stages.research(*a, **kw),
    )
    _module(
        monkeypatch, "agents.scriptwriter",
        write_script=lambda *a, **kw: stages.script(*a, **kw),
    )
    _module(
        monkeypatch, "video.stock",
        download_images=lambda *a, **kw: stages.download_images(*a, **kw),
        section_images=lambda *a, **kw: stages.section_images(*a, **kw),
    )
    _module(
        monkeypatch, "video.narrator",
        generate_narration=lambda *a, **kw: stages.narration(*a, **kw),
    )
    _module(
        monkeypatch, "video.creator",
        create_video=lambda *a, **kw: stages.video(*a, **kw),
    )
    _module(
        monkeypatch, "video.music",
        mix_music_with_narration=lambda *a, **kw: stages.music(*a, **kw),
    )
    monkeypatch.setattr(
        runner, "make_thumbnail",
        lambda *a, **kw: stages.thumbnail(*a, **kw),
    )
    # The upload refusals under test happen before the secret check;
    # pinning it off guarantees these tests never reach a real upload.
    monkeypatch.setattr(upload, "secret_ok", lambda: False)
    # Archiving would copy the fake render into the real library.
    monkeypatch.setattr(runner, "archive_project", lambda: None)

    yield stages

    state.clear()
    state.update(saved_state)
    stop_event.clear()


def _run(steps):
    runner.run_pipeline_thread(steps, topic_override="new topic")


def _post_upload():
    client = gui.app.test_client()
    return client.post(
        "/api/upload", json={}, headers={"Host": "localhost:7070"}
    )


def test_failed_full_run_clears_previous_media_and_text(pipeline):
    def fail(*args, **kwargs):
        raise RuntimeError("research exploded")

    pipeline.research = fail
    _run(ALL_STEPS)

    assert state["running"] is False
    assert "research exploded" in state["error"]
    assert state["research"] is None
    assert state["script"] is None
    assert state["video_path"] is None
    assert state["thumb_path"] is None


def test_failed_script_redo_keeps_research_but_clears_downstream(pipeline):
    def fail(*args, **kwargs):
        raise RuntimeError("script exploded")

    pipeline.script = fail
    _run(["script"])

    assert "script exploded" in state["error"]
    # Research is an input of a script-only redo, so it is kept...
    assert state["research"] == OLD_RESEARCH
    # ...but everything downstream of the script is cleared.
    assert state["script"] is None
    assert state["video_path"] is None
    assert state["thumb_path"] is None


def test_script_only_run_does_not_reattach_previous_video(pipeline):
    # The previous render is still on disk in the output directory.
    assert os.path.exists(pipeline.old_video)

    _run(["script"])

    assert state["error"] is None
    assert state["script"]["title"] == "New title"
    assert state["video_path"] is None


def test_failed_thumbnail_does_not_keep_previous_thumbnail(pipeline):
    def fail(*args, **kwargs):
        raise RuntimeError("thumbnail exploded")

    pipeline.thumbnail = fail
    _run(ALL_STEPS)

    # Thumbnail failure is non-fatal, but the previous thumbnail must
    # not stay attached to the new run.
    assert state["error"] is None
    assert state["video_path"] is not None
    assert state["thumb_path"] is None


def test_upload_refused_while_pipeline_running(pipeline):
    state["running"] = True

    response = _post_upload()

    assert response.get_json() == {
        "ok": False,
        "error": "Pipeline is still running — wait for it to finish before uploading",
    }
    assert state["uploading"] is False


def test_upload_refused_without_script(pipeline):
    state["script"] = None

    response = _post_upload()

    assert response.get_json() == {
        "ok": False,
        "error": "No script to upload — run the pipeline first",
    }
    assert state["uploading"] is False
