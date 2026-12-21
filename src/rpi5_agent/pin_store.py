"""Last successful measurements and a short history per physical board."""

import json
import os
import time
from pathlib import Path
from tempfile import NamedTemporaryFile
from uuid import uuid4


class PinStore:
    def __init__(self, directory: str, fake: bool):
        # A simulated board must never supply a reference for a real measurement.
        self.path = Path(directory) / ("examples.json" if fake else "boards.json")
        self.boards = {}
        self.targets = {}
        self.transient = {}
        if self.path.exists():
            try:
                data = json.loads(self.path.read_text(encoding="utf-8"))
                boards, targets = data["boards"], data["targets"]
                if not isinstance(boards, dict) or not isinstance(targets, dict):
                    raise ValueError
                if any(
                    not isinstance(b.get("history"), list)
                    or not isinstance(b.get("chat_id"), str)
                    or not all(isinstance(row, dict) for row in b["history"])
                    for b in boards.values()
                ):
                    raise ValueError
                if any(key not in boards for key in targets.values()):
                    raise ValueError
                self.boards, self.targets = boards, targets
            except (ValueError, TypeError, KeyError, AttributeError):
                self.path.rename(self.path.with_suffix(f".broken-{uuid4().hex}.json"))

    def get(self, device: str) -> dict:
        if device in self.targets:
            return self.boards[self.targets[device]]
        if device not in self.transient:
            self.transient[device] = {"history": [], "chat_id": uuid4().hex}
        return self.transient[device]

    def identify(self, device: str, digest: str | None) -> dict:
        if digest:
            self.targets[device] = digest
            if digest not in self.boards:
                # Keep the conversation started before the first information request finishes.
                first = self.transient.pop(device, {})
                self.boards[digest] = {"history": [], "chat_id": first.get("chat_id", uuid4().hex)}
        else:
            # Do not persist an unidentified board under its connection label.
            self.targets.pop(device, None)
        return self.get(device)

    def baseline(self, board: dict) -> dict | None:
        if not any(board is b for b in self.boards.values()):
            return None
        return max(
            (b["baseline"] for b in self.boards.values() if b is not board and b.get("baseline")),
            key=lambda record: record["at"],
            default=None,
        )

    def save(self, board: dict, summary: dict) -> None:
        board["history"].insert(0, summary)
        del board["history"][50:]
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temp = NamedTemporaryFile(mode="w", encoding="utf-8", dir=self.path.parent, delete=False)
        try:
            with temp:
                json.dump(
                    {"boards": self.boards, "targets": self.targets}, temp, ensure_ascii=False
                )
            for attempt in range(5):
                try:
                    os.replace(temp.name, self.path)
                    break
                except PermissionError:
                    if attempt == 4:
                        raise
                    time.sleep(0.01)
        finally:
            Path(temp.name).unlink(missing_ok=True)
