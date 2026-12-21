"""Confirm book, position and question together before collecting reading evidence."""

import asyncio
import sqlite3
import time

from .turns import current_turn, still_current


def _index(payload, key, default=None):
    value = payload.get(key, default)
    return value if type(value) is int and 0 <= value <= 2**31 - 1 else None


def _position(state):
    return tuple(state.get(key) for key in ("book_id", "chapter_index", "paragraph_index"))


class TogetherReadingMethods:
    async def _handle_reading_event(self, room, payload, kind):
        if not self.novel_library_enabled:
            await self.send_room_error(room, "小说书库已关闭", code="novel_disabled")
            return
        book_id = payload.get("book_id")
        if not isinstance(book_id, str) or not book_id or len(book_id) > 80:
            await self.send_room_error(room, "请先从书架选择一本书", code="novel_not_found")
            return
        # A resumed socket can start sending before the previous page's final
        # write settles. Serialize navigation and saving only inside this room.
        async with room.novel_lock:
            if room.integration_closed or room.mode != "novel":
                return
            if kind == "novel_progress":
                await self._update_novel_progress(room, payload)
                return
            sequence = _index(payload, "navigation_sequence", 0)
            index = _index(payload, "chapter_index", 0)
            if sequence is None or index is None:
                await self.send_room_error(room, "请重新选择章节", code="novel_position_invalid")
                return
            if sequence and sequence <= room.novel_navigation_sequence:
                return
            if kind == "novel_chapter_request" and book_id != room.novel_state.get("book_id"):
                await self.send_room_error(room, "当前书籍已改变，请重新打开", code="novel_book_changed")
                return
            await self._send_novel_chapter(room, book_id, index, include_chapters=kind == "novel_open",
                navigation_sequence=sequence, restore_progress=kind == "novel_open" and "chapter_index" not in payload)

    async def _send_novel_chapter(self, room, book_id, chapter_index, *, include_chapters=True,
                                  navigation_sequence=0, restore_progress=False, replayed=False):
        library = await self._novel_library_for_async(room)
        book = await asyncio.to_thread(library.get_book, book_id, user_id=room.user_id)
        if not book:
            await self.send_room_error(room, "书库中没有找到这本小说", code="novel_not_found")
            return
        previous = room.novel_state
        if replayed:
            navigation_sequence = previous.get("navigation_sequence", 0)
        saved = previous if previous.get("book_id") == book_id else book.get("progress", {})
        if restore_progress:
            chapter_index = saved.get("chapter_index", 0)
        chapter = await asyncio.to_thread(library.chapter, book_id, chapter_index)
        if not chapter or not chapter.get("paragraphs"):
            await self.send_room_error(room, "章节不存在或没有正文", code="novel_chapter_not_found")
            return
        count = len(chapter["paragraphs"])
        paragraph = saved.get("paragraph_index", 0) if saved.get("chapter_index") == chapter_index else 0
        position = {
            "book_id": book_id, "book_title": book.get("title") or "", "chapter_index": chapter_index,
            "chapter_title": chapter.get("title") or "", "paragraph_count": count,
            "paragraph_index": paragraph if 0 <= paragraph < count else 0,
            "progress_sequence": room.novel_progress_sequence, "navigation_sequence": navigation_sequence,
            "updated_at": previous.get("updated_at") if replayed else time.time(),
        }
        payload = {"type": "novel_chapter", "book": book, "book_id": book_id, "chapter": chapter, "state": position,
                   "navigation_sequence": navigation_sequence, "replayed": replayed}
        if include_chapters:
            payload["chapters"] = await asyncio.to_thread(library.chapters, book_id)
        if room.integration_closed or room.mode != "novel" or room.novel_state is not previous:
            return
        if not replayed:
            if _position(previous)[:2] != _position(position)[:2]:
                room.novel_context = ""
                room.active_turn = None
                room.cancel_generation()
            room.novel_navigation_sequence = max(navigation_sequence, room.novel_navigation_sequence)
            room.novel_state = position
        await self.send_room_payload(room, payload, websocket=room.websocket)
        if not replayed:
            await self._notify_shared_activity_updated(room, force=True)

    async def _update_novel_progress(self, room, payload):
        state = room.novel_state
        sequence = _index(payload, "progress_sequence", 0)
        chapter = _index(payload, "chapter_index")
        paragraph = _index(payload, "paragraph_index")
        if (payload.get("book_id") != state.get("book_id") or chapter != state.get("chapter_index")
                or payload.get("navigation_sequence", state.get("navigation_sequence")) != state.get("navigation_sequence")):
            return
        if (sequence is None or paragraph is None or paragraph >= state.get("paragraph_count", 0)):
            await self.send_room_error(room, "阅读位置超出当前章节，请重新定位", code="novel_position_invalid")
            return
        if sequence < room.novel_progress_sequence or (sequence and sequence == room.novel_progress_sequence):
            if sequence == room.novel_progress_sequence and paragraph == state.get("paragraph_index"):
                await self.send_room_payload(room, {"type": "novel_state", "state": state, "replayed": True},
                                             websocket=room.websocket)
            return
        if self.novel_auto_save_progress and room.user_id:
            library = await self._novel_library_for_async(room)
            try:
                saved = await asyncio.to_thread(library.save_progress, room.user_id, state["book_id"], chapter, paragraph)
            except (ValueError, OSError, sqlite3.Error):
                await self.send_room_error(room, "阅读进度未保存，请重试", code="novel_progress_failed")
                return
            paragraph = saved["paragraph_index"]
            room.novel_last_progress_at = time.monotonic()
        if room.integration_closed or room.mode != "novel" or room.novel_state is not state:
            return
        room.novel_progress_sequence = sequence
        room.novel_state = {**state, "paragraph_index": paragraph, "progress_sequence": sequence, "updated_at": time.time()}
        await self.send_room_payload(room, {"type": "novel_state", "state": room.novel_state}, websocket=room.websocket)
        await self._notify_shared_activity_updated(room)

    async def _reply_to_novel_user(self, room, text, *, selected_text="", payload=None):
        turn = current_turn(room)
        payload = payload or {}
        state = room.novel_state
        local = payload.get("source") == "reader_input" and not payload.get("book_id")
        position = None
        if local or not state.get("book_id"):
            if payload.get("book_id"):
                await self.send_room_error(room, "阅读位置待确认，请重新打开这本书", code="novel_book_changed")
                return
            evidence = "本轮没有授权引用书库中的其他内容。"
            if selected_text:
                evidence += "\n用户在本机选中的原文：\n" + selected_text[:2400]
        else:
            book, chapter, paragraph = _position(state)
            selected = _index(payload, "paragraph_index", paragraph)
            if (payload.get("book_id", book) != book or _index(payload, "chapter_index", chapter) != chapter
                    or selected is None or selected > paragraph):
                await self.send_room_error(room, "请同步当前书籍和阅读位置后再提问", code="novel_position_changed")
                return
            library = await self._novel_library_for_async(room)
            context = await asyncio.to_thread(
                library.reading_context, user_id=room.user_id, book_id=book, chapter_index=chapter,
                paragraph_index=selected, query=text, top_k=self.novel_retrieval_top_k, selected_text=selected_text)
            if not context:
                await self.send_room_error(room, "请重新选择已读的段落", code="novel_selection_changed")
                return
            evidence = library.format_context(context)
            position = (book, chapter, selected)
        if not still_current(room, turn) or room.mode != "novel":
            return
        previous = room.novel_dialogue_position
        # Keep existing history intact for its owner, but do not let a prior
        # book or an answer from further ahead become new reading evidence.
        if not position or not previous or position[0] != previous[0] or position[1:] < previous[1:]:
            room.novel_history_offset = len(room.history)
        room.novel_dialogue_position = position
        room.novel_context = evidence
        try:
            await self._reply_to_user(room, text, utterance_id=payload.get("utterance_id", ""),
                                      input_source="reader_input")
        finally:
            if room.novel_context is evidence:
                room.novel_context = ""
