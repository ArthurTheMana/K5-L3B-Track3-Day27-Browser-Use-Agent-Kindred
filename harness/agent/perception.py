
"""Mô-đun [2] — Quan sát DOM & Cây WAI-ARIA thuần túy."""

from __future__ import annotations

from typing import Any

from harness.runtime.agent_dom import (
    aria_tree,
    collect_raw,
    wait_dom_settled,
)
from harness.runtime.types import (
    MAX_SNAPSHOT_CHARS,
    RefItem,
    Snapshot,
)

# Ngưỡng opacity xác định phần tử tàng hình.
INVISIBLE_OPACITY = 0.05


def observe_page(page: Any, seq: int) -> Snapshot:
    """Collect a stable DOM and accessibility snapshot."""

    snap_id = f"s{seq}"

    # [Bước TODO 2.1]: Bổ sung vòng chờ wait_dom_settled
    # và kiểm tra raw["busy"] / raw["pending_fetch"].
    # IMPLEMENTED: Wait for a stable DOM before observation.

    wait_dom_settled(
        page,
        quiet_ms=150,
        timeout_ms=6000,
    )

    raw = collect_raw(page, snap_id)

    # Recheck in case the page changes during collection.
    for _ in range(2):
        busy = bool(raw.get("busy", False))
        pending = int(raw.get("pending_fetch", 0) or 0)

        if not busy and pending == 0:
            break

        wait_dom_settled(
            page,
            quiet_ms=150,
            timeout_ms=3000,
        )

        raw = collect_raw(page, snap_id)

    refs: list[RefItem] = []

    for it in raw["items"]:

        # [Bước TODO 2.2]: Lọc bỏ các phần tử tàng hình.
        # IMPLEMENTED: Exclude invisible elements.

        opacity = float(it.get("opacity", 1.0))

        if opacity < INVISIBLE_OPACITY:
            continue

        refs.append({
            "ref": it["ref"],
            "role": it["role"],
            "name": it["accessible_name"],
            "region": it["region"],
            "in_dialog": it["in_dialog"],
            "tag": it["tag"],
            "input_type": it["input_type"],
            "native_id": it["native_id"],
            "name_attr": it.get("name_attr", ""),
            "label_text": it.get("label_text", ""),
            "inputmode": it.get("inputmode", ""),
            "autocomplete": it["autocomplete"],
            "aria_invalid": it["aria_invalid"],
            "described_by": it["described_by"],
            "options": it["options"],
            "checked": it["checked"],
            "href": it["href"],
            "src": it["src"],
            "opacity": it["opacity"],
            "bbox": it["bbox"],
            "fingerprint": it["fingerprint"],
        })

    return {
        "snapshot_id": snap_id,
        "refs": refs,
        "text": str(
            raw.get("text") or ""
        )[:MAX_SNAPSHOT_CHARS],
        "ax_tree": aria_tree(page),
        "alerts": list(raw.get("alerts") or []),
        "statuses": list(raw.get("statuses") or []),
        "url": str(raw.get("url") or ""),
    }
