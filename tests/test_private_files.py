"""What counts as a private file on Windows: a regular file inside the user's profile, never a link."""

import os

from mhphotos_lightroom_mcp import private_files


def test_windows_rule_wants_a_regular_file_inside_the_profile(tmp_path, monkeypatch):
    monkeypatch.setattr(private_files, "WINDOWS", True)
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr("pathlib.Path.home", lambda: home)
    inside, outside = home / "token", tmp_path / "token"
    inside.write_text("x")
    outside.write_text("x")
    assert private_files.is_private_file(os.stat(inside), inside)
    assert not private_files.is_private_file(os.stat(outside), outside)
    assert not private_files.is_private_file(os.stat(home), home)  # a folder is no file
    assert private_files.is_private_dir(os.stat(home), home)
    assert not private_files.is_private_dir(os.stat(tmp_path), tmp_path)
