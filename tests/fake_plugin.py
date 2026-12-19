"""Stand-in for the Lua plugin: speaks the real bridge HTTP protocol, answers from a MockAdapter."""

import base64
import json
import threading
import urllib.error
import urllib.request

from mhphotos_lightroom_mcp.adapters import MockAdapter, NotFoundError, PhotoFilter


def _post(base, token, path, payload, timeout=15):
    req = urllib.request.Request(
        base + path,
        data=json.dumps(payload).encode(),
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read())


class FakePlugin:
    def __init__(self, bridge, backing=None, legacy=False):
        self.bridge = bridge
        self.legacy = legacy  # True: behaves like a plug-in before 0.1.28 (no get_photos/get_previews)
        self.calls: list[tuple[str, dict]] = []
        self.backing = backing or MockAdapter()
        self.commands: list[str] = []
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._loop, daemon=True)

    def start(self):
        self._thread.start()
        return self

    def stop(self):
        self._stop.set()
        self._thread.join(timeout=5)

    def _loop(self):
        while not self._stop.is_set():
            try:
                msg = _post(self.bridge.url, self.bridge.token, "/v1/poll", {})
            except (urllib.error.URLError, OSError):
                continue
            cmd = msg.get("command")
            if not cmd:
                continue
            self.commands.append(cmd["name"])
            self.calls.append((cmd["name"], cmd["args"]))
            try:
                data = self._run(cmd["name"], cmd["args"])
                result = {"id": cmd["id"], "ok": True, "data": data}
            except NotFoundError as exc:
                result = {"id": cmd["id"], "ok": False, "error": f"not_found: {exc}"}
            except LookupError as exc:  # like the real plug-in's Commands.run
                result = {"id": cmd["id"], "ok": False, "error": str(exc)}
            _post(self.bridge.url, self.bridge.token, "/v1/result", result)

    def _run(self, name, a):
        b = self.backing
        if name == "list_collections":
            return {"collections": [c.summary(a.get("include_counts", False)) for c in b.list_collections()]}
        if name == "list_photos":
            filters = PhotoFilter(**a["filters"]) if a.get("filters") else None
            photos, total = b.list_photos(a["collection_id"], a["limit"], a["offset"], filters)
            return {"total": total, "photos": [p.metadata() for p in photos]}
        if name == "get_photo":
            return b.get_photo(a["photo_id"]).metadata()
        if name == "get_photos" and not self.legacy:
            out = []
            for pid in a["photo_ids"]:
                try:
                    out.append(b.get_photo(pid).metadata())
                except NotFoundError:
                    out.append({"id": pid, "error": "not_found"})
            return {"photos": out}
        if name == "get_previews" and not self.legacy:
            out = []
            for pid in a["photo_ids"]:
                try:
                    out.append({"id": pid, "image_base64": base64.b64encode(b.get_preview(pid, a["size"])).decode()})
                except NotFoundError:
                    out.append({"id": pid, "error": "not_found"})
            return {"previews": out}
        if name == "selftest":
            return {"environment": "fake", "checks": [{"name": "fake plugin", "ok": True, "detail": ""}]}
        if name == "get_preview":
            return {"image_base64": base64.b64encode(b.get_preview(a["photo_id"], a["size"])).decode()}
        if name == "get_develop_settings":
            return {"settings": b.get_develop_settings(a["photo_id"])}
        if name == "list_presets":
            return {"presets": b.list_presets()}
        if name == "apply_preset":
            return b.apply_preset(a["photo_ids"], a["preset"])
        if name == "apply_develop_settings":
            return b.apply_develop_settings(a["photo_ids"], a["settings"])
        if name == "create_preset":
            return b.create_preset(a["name"], a["settings"])
        if name == "create_collection":
            return b.create_collection(a["name"], a.get("parent"))
        if name == "create_smart_collection":
            return b.create_smart_collection(a["name"], a.get("parent"), a["rules"])
        if name == "create_keyword":
            return b.create_keyword(a["name"], a["synonyms"], a["include_on_export"])
        if name == "build_smart_previews":
            return b.build_smart_previews(a["photo_ids"])
        if name == "add_photo":
            return b.import_photo(a["path"], a.get("collection_id"))
        if name == "webhook_list":
            return b.list_webhooks()
        if name == "webhook_send":
            return b.send_webhook(a["name"], a.get("payload", {}))
        if name == "set_custom_metadata":
            return b.set_custom_metadata(a["photo_ids"], a.get("status"), a.get("note"))
        if name == "auto_tone":
            return b.auto_tone(a["photo_ids"], a.get("white_balance", False))
        if name == "move_collection":
            return b.move_collection(a["collection_id"], a["parent"])
        if name == "add_to_collection":
            return b.add_to_collection(a["collection_id"], a["photo_ids"])
        if name == "pair_usage":
            return b.pair_usage(a["photo_ids"], a.get("ignore_sets") or [], a.get("refresh", False))
        if name == "transfer_pair_metadata":
            return b.transfer_pair_metadata(a["pairs"], a.get("collections", False), a.get("ignore_sets") or [],
                                            a.get("dry_run", False))
        if name == "remove_from_collection":
            return b.remove_from_collection(a["collection_id"], a["photo_ids"])
        if name == "set_color_label":
            return b.set_color_label(a["photo_ids"], a["label"])
        if name == "set_title_caption":
            return b.set_title_caption(a["photo_ids"], a.get("title"), a.get("caption"))
        if name == "remove_keywords":
            return b.remove_keywords(a["photo_ids"], a["keywords"])
        if name == "create_virtual_copies":
            return b.create_virtual_copies(a["photo_ids"])
        if name == "set_rating":
            return b.set_rating(a["photo_ids"], a["rating"])
        if name == "set_flag":
            return b.set_flag(a["photo_ids"], a["flag"])
        if name == "add_keywords":
            return b.add_keywords(a["photo_ids"], a["keywords"])
        if name == "export_photos":
            opts = {k: a[k] for k in ("long_edge", "quality", "sharpen") if k in a}
            return b.export_photos(a["photo_ids"], a["dest_dir"], opts or None)
        raise LookupError(f"unknown command: {name}")

