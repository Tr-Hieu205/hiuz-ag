from __future__ import annotations

import asyncio
from typing import Any

from fastapi import WebSocket

from app.database import DEFAULT_WORKSPACE_ID


def _member_sort_key(member_id: str) -> tuple[int, int | str]:
    try:
        return (0, int(member_id))
    except ValueError:
        return (1, member_id)


class ConnectionManager:
    """Tracks multi-tab WebSocket connections scoped by workspace_id and member_id."""

    def __init__(self) -> None:
        self.rooms: dict[str, dict[str, set[WebSocket]]] = {}
        self._ws_tokens: dict[WebSocket, str | None] = {}
        self._lock = asyncio.Lock()

    async def health_snapshot(self) -> dict[str, Any]:
        async with self._lock:
            active_rooms = len(self.rooms)
            online_members_total = sum(len(room) for room in self.rooms.values())
            active_connections = sum(
                len(sockets)
                for room in self.rooms.values()
                for sockets in room.values()
            )
        return {
            "status": "ok",
            "active_rooms": active_rooms,
            "online_members_total": online_members_total,
            "active_connections": active_connections,
        }

    async def online_members(self, workspace_id: str = DEFAULT_WORKSPACE_ID) -> list[str]:
        wid = workspace_id or DEFAULT_WORKSPACE_ID
        async with self._lock:
            room = self.rooms.get(wid, {})
            return sorted(room.keys(), key=_member_sort_key)

    async def connect(
        self,
        member_id: str,
        websocket: WebSocket,
        workspace_id: str = DEFAULT_WORKSPACE_ID,
        access_token: str | None = None,
    ) -> list[str]:
        wid = workspace_id or DEFAULT_WORKSPACE_ID
        await websocket.accept()
        async with self._lock:
            room = self.rooms.setdefault(wid, {})
            sockets = room.setdefault(member_id, set())
            was_empty = len(sockets) == 0
            sockets.add(websocket)
            self._ws_tokens[websocket] = access_token
            members = sorted(room.keys(), key=_member_sort_key)

        presence_frame = {
            "type": "presence",
            "online_members": members,
            "count": len(members),
        }
        await self.broadcast(presence_frame, workspace_id=wid)
        return members

    async def disconnect(
        self,
        member_id: str,
        websocket: WebSocket,
        workspace_id: str = DEFAULT_WORKSPACE_ID,
    ) -> None:
        wid = workspace_id or DEFAULT_WORKSPACE_ID
        presence_changed = False
        members: list[str] = []
        async with self._lock:
            self._ws_tokens.pop(websocket, None)
            room = self.rooms.get(wid)
            if room is not None:
                sockets = room.get(member_id)
                if sockets is not None:
                    sockets.discard(websocket)
                    if not sockets:
                        room.pop(member_id, None)
                        presence_changed = True
                if not room:
                    self.rooms.pop(wid, None)
                else:
                    members = sorted(room.keys(), key=_member_sort_key)

        if presence_changed:
            await self.broadcast(
                {
                    "type": "presence",
                    "online_members": members,
                    "count": len(members),
                },
                workspace_id=wid,
            )

    async def send_personal(self, websocket: WebSocket, payload: dict[str, Any]) -> None:
        try:
            await websocket.send_json(payload)
        except Exception:
            pass

    async def _send_batch(
        self,
        targets: list[tuple[str, str, WebSocket]],
        payload: dict[str, Any],
    ) -> None:
        if not targets:
            return
        results = await asyncio.gather(
            *(asyncio.wait_for(ws.send_json(payload), timeout=2.0) for _, _, ws in targets),
            return_exceptions=True,
        )
        dead = [
            (wid, member_id, ws)
            for (wid, member_id, ws), res in zip(targets, results)
            if isinstance(res, Exception)
        ]
        if not dead:
            return

        changed_rooms: dict[str, list[str]] = {}
        async with self._lock:
            for wid, member_id, ws in dead:
                self._ws_tokens.pop(ws, None)
                room = self.rooms.get(wid)
                if room is None:
                    continue
                sockets = room.get(member_id)
                if sockets is not None:
                    sockets.discard(ws)
                    if not sockets:
                        room.pop(member_id, None)
                        changed_rooms[wid] = sorted(room.keys(), key=_member_sort_key)
                if not room:
                    self.rooms.pop(wid, None)

        for wid, members in changed_rooms.items():
            await self.broadcast(
                {
                    "type": "presence",
                    "online_members": members,
                    "count": len(members),
                },
                workspace_id=wid,
            )

    async def broadcast(
        self,
        payload: dict[str, Any],
        workspace_id: str = DEFAULT_WORKSPACE_ID,
    ) -> None:
        wid = workspace_id or DEFAULT_WORKSPACE_ID
        async with self._lock:
            room = self.rooms.get(wid, {})
            targets = [
                (wid, member_id, ws)
                for member_id, sockets in room.items()
                for ws in list(sockets)
            ]
        await self._send_batch(targets, payload)

    async def broadcast_all(self, payload: dict[str, Any]) -> None:
        async with self._lock:
            targets = [
                (wid, member_id, ws)
                for wid, room in self.rooms.items()
                for member_id, sockets in room.items()
                for ws in list(sockets)
            ]
        await self._send_batch(targets, payload)

    async def revoke_room(
        self,
        workspace_id: str,
        payload: dict[str, Any],
        *,
        close_code: int = 4403,
        exclude_token: str | None = None,
    ) -> None:
        wid = workspace_id or DEFAULT_WORKSPACE_ID
        async with self._lock:
            room = self.rooms.get(wid, {})
            targets = [
                ws
                for sockets in room.values()
                for ws in list(sockets)
                if exclude_token is None or self._ws_tokens.get(ws) != exclude_token
            ]

        async def _kick(ws: WebSocket) -> None:
            try:
                await ws.send_json(payload)
            except Exception:
                pass
            try:
                await ws.close(code=close_code)
            except Exception:
                pass

        if targets:
            await asyncio.gather(*(_kick(ws) for ws in targets), return_exceptions=True)
