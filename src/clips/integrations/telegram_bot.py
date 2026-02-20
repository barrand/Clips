"""ApprovalOrchestrator: Telegram bot for human review at each gate."""

from __future__ import annotations

import json
import os
import textwrap
from typing import Any

import structlog
from sqlalchemy.orm import Session, sessionmaker
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

from clips.db.models import ApprovalDecision, ContentItem, ContentStatus
from clips.agents.clip_assembly import _merge_overlapping_shots
from clips.agents.episode_analyzer import get_attributed_dialogue, load_cached_analysis
from clips.media.subtitle_ops import (
    EpisodeIndex,
    get_dialogue_for_range,
    scan_media_library,
)
from clips.orchestrator.state_machine import (
    get_items_by_status,
    increment_approved,
    increment_rejected,
    record_approval,
    transition,
)

logger = structlog.get_logger()


class ApprovalBot:
    def __init__(
        self,
        token: str,
        chat_id: str,
        session_factory: sessionmaker[Session],
        media_library_path: str = "./media_library",
        on_rejection_callback: Any | None = None,
        on_generate_callback: Any | None = None,
        on_assemble_callback: Any | None = None,
    ):
        self.token = token
        self.chat_id = str(chat_id)
        self.session_factory = session_factory
        self.media_library_path = media_library_path
        self.on_rejection_callback = on_rejection_callback
        self.on_generate_callback = on_generate_callback
        self.on_assemble_callback = on_assemble_callback
        self._app: Application | None = None
        self._pending_rejections: dict[int, int] = {}
        self._pending_rejection_gate: dict[int, str] = {}
        self._pending_revisions: dict[int, int] = {}

    def build_app(self) -> Application:
        self._app = (
            Application.builder()
            .token(self.token)
            .build()
        )
        self._app.add_handler(CommandHandler("start", self._cmd_start))
        self._app.add_handler(CommandHandler("status", self._cmd_status))
        self._app.add_handler(CommandHandler("queue", self._cmd_queue))
        self._app.add_handler(CommandHandler("generate", self._cmd_generate))
        self._app.add_handler(CommandHandler("assemble", self._cmd_assemble))
        self._app.add_handler(CommandHandler("posted", self._cmd_posted))
        self._app.add_handler(CommandHandler("metrics", self._cmd_metrics))
        self._app.add_handler(CallbackQueryHandler(self._handle_callback))
        self._app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, self._handle_text))
        return self._app

    def _check_auth(self, update: Update) -> bool:
        chat_id = str(update.effective_chat.id)
        if chat_id != self.chat_id:
            logger.warning("unauthorized_access", chat_id=chat_id)
            return False
        return True

    def _format_script(self, item: ContentItem, episodes: list[EpisodeIndex]) -> str:
        """Format an edit plan as a human-readable script with character attribution."""
        analyses: dict[str, dict] = {}
        for ep in episodes:
            cached = load_cached_analysis(ep)
            if cached:
                analyses[ep.episode.upper()] = cached

        lines: list[str] = []
        lines.append(f"#{item.id}  {item.idea_title}")
        lines.append(f"{item.idea_concept}")
        lines.append("")
        lines.append(f'[TITLE CARD]  "{item.script_hook}"')
        lines.append("")

        if item.script_shot_list:
            try:
                shots = _merge_overlapping_shots(json.loads(item.script_shot_list))
            except json.JSONDecodeError:
                shots = []

            for shot in shots[:10]:
                shot_num = shot.get("shot_number", "?")
                ep_code = shot.get("episode", "")
                ep_title = shot.get("episode_title", "")
                ts_start = shot.get("timestamp_start", "")
                ts_end = shot.get("timestamp_end", "")
                description = shot.get("description", "")
                overlay = shot.get("text_overlay", "")

                header = f"SCENE {shot_num}"
                if ep_title:
                    header += f'  "{ep_title}"'
                lines.append(header)

                if description:
                    lines.append(description)

                analysis = analyses.get(ep_code.upper())
                if analysis:
                    attributed = get_attributed_dialogue(analysis, ts_start, ts_end)
                    if attributed:
                        lines.append("")
                        for d in attributed[:10]:
                            lines.append(f'  {d["character"].upper()}: "{d["line"]}"')
                else:
                    dialogue = get_dialogue_for_range(episodes, ep_code, ts_start, ts_end)
                    if dialogue:
                        lines.append("")
                        for d in dialogue[:8]:
                            lines.append(f'  "{d}"')

                if overlay:
                    lines.append(f"\n  [on screen: {overlay}]")

                lines.append("")

        lines.append("---")
        if item.script_caption:
            lines.append(f"Caption: {item.script_caption}")
        if item.script_hashtags:
            lines.append(f"Tags: {item.script_hashtags}")

        return "\n".join(lines)

    async def send_script_for_review(self, item: ContentItem) -> None:
        if not self._app:
            raise RuntimeError("Bot app not initialized")

        try:
            episodes = scan_media_library(self.media_library_path)
        except Exception:
            episodes = []

        message = self._format_script(item, episodes)

        if len(message) > 4000:
            message = message[:3950] + "\n... (truncated)"

        keyboard = InlineKeyboardMarkup([
            [
                InlineKeyboardButton("Approve", callback_data=f"g1_approve_{item.id}"),
                InlineKeyboardButton("Reject", callback_data=f"g1_reject_{item.id}"),
                InlineKeyboardButton("Revise", callback_data=f"g1_revise_{item.id}"),
            ]
        ])

        await self._app.bot.send_message(
            chat_id=self.chat_id,
            text=message,
            reply_markup=keyboard,
        )
        logger.info("script_sent_for_review", content_item_id=item.id)

    async def send_preview_for_review(self, item: ContentItem) -> None:
        """Send an assembled video preview for Gate 2 approval."""
        if not self._app:
            raise RuntimeError("Bot app not initialized")

        caption = (
            f"--- PREVIEW REVIEW (Gate 2) ---\n"
            f"ID: {item.id}\n"
            f"Title: {item.idea_title}\n\n"
            f"Caption: {item.script_caption or '(none)'}\n"
            f"Hashtags: {item.script_hashtags or '(none)'}\n\n"
            f"Review the video above. Approve to queue for posting."
        )

        if len(caption) > 1024:
            caption = caption[:1000] + "\n... (truncated)"

        keyboard = InlineKeyboardMarkup([
            [
                InlineKeyboardButton("Approve", callback_data=f"g2_approve_{item.id}"),
                InlineKeyboardButton("Reject", callback_data=f"g2_reject_{item.id}"),
            ]
        ])

        if item.preview_path and os.path.exists(item.preview_path):
            with open(item.preview_path, "rb") as video_file:
                await self._app.bot.send_video(
                    chat_id=self.chat_id,
                    video=video_file,
                    caption=caption,
                    reply_markup=keyboard,
                    supports_streaming=True,
                )
        else:
            await self._app.bot.send_message(
                chat_id=self.chat_id,
                text=f"{caption}\n\n(Video file not found: {item.preview_path})",
                reply_markup=keyboard,
            )

        logger.info("preview_sent_for_review", content_item_id=item.id)

    async def send_alert(self, message: str) -> None:
        if not self._app:
            raise RuntimeError("Bot app not initialized")
        await self._app.bot.send_message(chat_id=self.chat_id, text=message)

    async def _cmd_start(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._check_auth(update):
            return
        await update.message.reply_text(
            "Clips Bot active.\n\n"
            "Commands:\n"
            "/status - Pipeline status\n"
            "/queue - View pending approvals\n"
            "/generate - Generate a new batch of edit plans now\n"
            "/assemble - Assemble approved plans into video clips now\n"
            "/posted <id> <url> - Confirm manual post\n"
            "/metrics <id> views=N likes=N shares=N comments=N watch=N"
        )

    async def _cmd_status(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._check_auth(update):
            return

        with self.session_factory() as session:
            counts = {}
            for status in ContentStatus:
                count = session.query(ContentItem).filter(ContentItem.status == status).count()
                if count > 0:
                    counts[status.value] = count

            lines = ["Pipeline Status:"]
            for status_name, count in counts.items():
                lines.append(f"  {status_name}: {count}")

            if not counts:
                lines.append("  (empty pipeline)")

            await update.message.reply_text("\n".join(lines))

    async def _cmd_queue(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._check_auth(update):
            return

        with self.session_factory() as session:
            pending = get_items_by_status(session, ContentStatus.SCRIPT_DRAFTED)
            if not pending:
                await update.message.reply_text("No scripts pending review.")
                return

            lines = ["Pending Script Reviews:"]
            for item in pending[:10]:
                lines.append(f"  #{item.id}: {item.idea_title}")
            await update.message.reply_text("\n".join(lines))

    async def _cmd_generate(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._check_auth(update):
            return

        if not self.on_generate_callback:
            await update.message.reply_text("Generation not configured.")
            return

        await update.message.reply_text("Generating a new batch of edit plans... this takes ~30s.")

        try:
            self.on_generate_callback()
        except Exception as e:
            logger.error("manual_generation_failed", error=str(e))
            await update.message.reply_text(f"Generation failed: {e}")

    async def _cmd_assemble(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._check_auth(update):
            return

        if not self.on_assemble_callback:
            await update.message.reply_text("Assembly not configured.")
            return

        with self.session_factory() as session:
            from clips.orchestrator.state_machine import get_items_by_status
            approved = get_items_by_status(session, ContentStatus.SCRIPT_APPROVED)
            if not approved:
                await update.message.reply_text("No approved scripts to assemble. Approve some edit plans first.")
                return
            count = len(approved)

        await update.message.reply_text(
            f"Assembling {count} approved edit plan(s) into video clips...\n"
            "This involves cutting, overlaying, and encoding — may take a few minutes."
        )

        try:
            self.on_assemble_callback()
        except Exception as e:
            logger.error("manual_assembly_failed", error=str(e))
            await update.message.reply_text(f"Assembly failed: {e}")

    async def _cmd_posted(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._check_auth(update):
            return

        args = context.args
        if not args or len(args) < 2:
            await update.message.reply_text("Usage: /posted <content_id> <tiktok_url>")
            return

        try:
            content_id = int(args[0])
            tiktok_url = args[1]
        except (ValueError, IndexError):
            await update.message.reply_text("Usage: /posted <content_id> <tiktok_url>")
            return

        with self.session_factory() as session:
            item = session.query(ContentItem).get(content_id)
            if not item:
                await update.message.reply_text(f"Content #{content_id} not found.")
                return
            postable = {ContentStatus.PREVIEW_APPROVED, ContentStatus.PUBLISH_SCHEDULED}
            if item.status not in postable:
                await update.message.reply_text(
                    f"Content #{content_id} is in status {item.status.value}. "
                    "Needs to be preview_approved or publish_scheduled."
                )
                return

            from datetime import datetime, timezone
            item.platform_post_id = tiktok_url
            item.posted_at = datetime.now(timezone.utc)
            transition(session, item, ContentStatus.POSTED, details=f"Manual post confirmed: {tiktok_url}")
            session.commit()
            await update.message.reply_text(f"Content #{content_id} marked as posted.")

    async def _cmd_metrics(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._check_auth(update):
            return

        args = context.args
        if not args or len(args) < 2:
            await update.message.reply_text(
                "Usage: /metrics <content_id> views=N likes=N shares=N comments=N watch=N"
            )
            return

        try:
            content_id = int(args[0])
            metrics = {}
            for arg in args[1:]:
                key, val = arg.split("=")
                metrics[key] = float(val) if "." in val else int(val)
        except (ValueError, IndexError):
            await update.message.reply_text("Invalid format. Example: /metrics 5 views=1000 likes=50")
            return

        with self.session_factory() as session:
            from clips.db.models import PerformanceMetric
            item = session.query(ContentItem).get(content_id)
            if not item or item.status != ContentStatus.POSTED:
                await update.message.reply_text(f"Content #{content_id} not found or not posted.")
                return

            metric = PerformanceMetric(
                content_item_id=content_id,
                platform="tiktok",
                views=metrics.get("views", 0),
                likes=metrics.get("likes", 0),
                shares=metrics.get("shares", 0),
                comments=metrics.get("comments", 0),
                avg_watch_time_seconds=metrics.get("watch"),
            )
            session.add(metric)
            session.commit()
            await update.message.reply_text(
                f"Metrics recorded for #{content_id}: {metrics}"
            )

    async def _handle_callback(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        query = update.callback_query
        if not self._check_auth(update):
            await query.answer("Unauthorized.")
            return

        data = query.data
        parts = data.split("_")

        if len(parts) < 3:
            await query.answer("Invalid action.")
            return

        gate = parts[0]
        action = parts[1]
        content_id = int(parts[2])

        if gate == "g1":
            await self._handle_gate1(query, action, content_id)
        elif gate == "g2":
            await self._handle_gate2(query, action, content_id)
        else:
            await query.answer("Unknown gate.")

    async def _handle_gate1(self, query, action: str, content_id: int) -> None:
        with self.session_factory() as session:
            item = session.query(ContentItem).get(content_id)
            if not item:
                await query.answer("Content not found.")
                return

            if item.status != ContentStatus.SCRIPT_DRAFTED:
                await query.answer(f"Already processed (status: {item.status.value}).")
                return

            user_id = str(query.from_user.id) if query.from_user else "unknown"

            if action == "approve":
                record_approval(
                    session, item, "gate1_script",
                    ApprovalDecision.APPROVED, decided_by=user_id,
                )
                transition(session, item, ContentStatus.SCRIPT_APPROVED, details="Gate 1 approved")
                increment_approved(session)
                session.commit()
                await query.answer("Approved!")
                await query.edit_message_reply_markup(reply_markup=None)
                await query.message.reply_text(f"#{item.id} '{item.idea_title}' APPROVED. Queued for assembly.")

            elif action == "reject":
                self._pending_rejections[query.from_user.id] = content_id
                self._pending_rejection_gate[query.from_user.id] = "gate1"
                await query.answer("Send rejection reason...")
                await query.edit_message_reply_markup(reply_markup=None)
                await query.message.reply_text(
                    f"Rejecting #{item.id}. Please reply with the reason:"
                )

            elif action == "revise":
                self._pending_revisions[query.from_user.id] = content_id
                await query.answer("Send revision feedback...")
                await query.edit_message_reply_markup(reply_markup=None)
                await query.message.reply_text(
                    f"Revising #{item.id}. Please reply with your feedback:"
                )

    async def _handle_gate2(self, query, action: str, content_id: int) -> None:
        with self.session_factory() as session:
            item = session.query(ContentItem).get(content_id)
            if not item:
                await query.answer("Content not found.")
                return

            if item.status != ContentStatus.CLIPS_ASSEMBLED:
                await query.answer(f"Already processed (status: {item.status.value}).")
                return

            user_id = str(query.from_user.id) if query.from_user else "unknown"

            if action == "approve":
                record_approval(
                    session, item, "gate2_preview",
                    ApprovalDecision.APPROVED, decided_by=user_id,
                )
                transition(session, item, ContentStatus.PREVIEW_APPROVED, details="Gate 2 preview approved")
                session.commit()
                await query.answer("Preview approved!")
                await query.edit_message_reply_markup(reply_markup=None)
                await query.message.reply_text(
                    f"#{item.id} '{item.idea_title}' PREVIEW APPROVED.\n"
                    f"Ready for posting. Use /posted {item.id} <tiktok_url> after uploading."
                )

            elif action == "reject":
                self._pending_rejections[query.from_user.id] = content_id
                self._pending_rejection_gate[query.from_user.id] = "gate2"
                await query.answer("Send rejection reason...")
                await query.edit_message_reply_markup(reply_markup=None)
                await query.message.reply_text(
                    f"Rejecting preview #{item.id}. Please reply with the reason:"
                )

    async def _handle_text(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._check_auth(update):
            return

        user_id = update.effective_user.id
        text = update.message.text.strip()

        if user_id in self._pending_rejections:
            content_id = self._pending_rejections.pop(user_id)
            gate = self._pending_rejection_gate.pop(user_id, "gate1")
            if gate == "gate2":
                await self._finalize_preview_rejection(update, content_id, text)
            else:
                await self._finalize_rejection(update, content_id, text)
        elif user_id in self._pending_revisions:
            content_id = self._pending_revisions.pop(user_id)
            await self._finalize_revision(update, content_id, text)

    async def _finalize_rejection(self, update: Update, content_id: int, reason: str) -> None:
        with self.session_factory() as session:
            item = session.query(ContentItem).get(content_id)
            if not item or item.status != ContentStatus.SCRIPT_DRAFTED:
                await update.message.reply_text("Content no longer in reviewable state.")
                return

            user_id = str(update.effective_user.id)

            existing_reasons = item.rejection_reasons or ""
            item.rejection_reasons = (
                f"{existing_reasons}\n[Gate 1] {reason}".strip()
            )

            record_approval(
                session, item, "gate1_script",
                ApprovalDecision.REJECTED, reason=reason, decided_by=user_id,
            )
            transition(session, item, ContentStatus.SCRIPT_REJECTED, details=f"Rejected: {reason}")
            increment_rejected(session)
            session.commit()

            await update.message.reply_text(
                f"#{item.id} '{item.idea_title}' REJECTED.\nReason: {reason}\n"
                "Will re-generate with feedback."
            )

            if self.on_rejection_callback:
                self.on_rejection_callback(content_id)

    async def _finalize_preview_rejection(self, update: Update, content_id: int, reason: str) -> None:
        with self.session_factory() as session:
            item = session.query(ContentItem).get(content_id)
            if not item or item.status != ContentStatus.CLIPS_ASSEMBLED:
                await update.message.reply_text("Content no longer in reviewable state.")
                return

            user_id = str(update.effective_user.id)
            existing_reasons = item.rejection_reasons or ""
            item.rejection_reasons = f"{existing_reasons}\n[Gate 2] {reason}".strip()

            record_approval(
                session, item, "gate2_preview",
                ApprovalDecision.REJECTED, reason=reason, decided_by=user_id,
            )
            transition(session, item, ContentStatus.FAILED, details=f"Preview rejected: {reason}")
            session.commit()

            await update.message.reply_text(
                f"#{item.id} '{item.idea_title}' preview REJECTED.\nReason: {reason}\n"
                "Item marked as failed. Generate new ideas with /generate."
            )

    async def _finalize_revision(self, update: Update, content_id: int, feedback: str) -> None:
        with self.session_factory() as session:
            item = session.query(ContentItem).get(content_id)
            if not item or item.status != ContentStatus.SCRIPT_DRAFTED:
                await update.message.reply_text("Content no longer in reviewable state.")
                return

            user_id = str(update.effective_user.id)

            existing_reasons = item.rejection_reasons or ""
            item.rejection_reasons = (
                f"{existing_reasons}\n[Revise] {feedback}".strip()
            )

            record_approval(
                session, item, "gate1_script",
                ApprovalDecision.REVISE, reason=feedback, decided_by=user_id,
            )
            transition(session, item, ContentStatus.SCRIPT_REJECTED, details=f"Revision requested: {feedback}")
            session.commit()

            await update.message.reply_text(
                f"#{item.id} '{item.idea_title}' sent for REVISION.\nFeedback: {feedback}"
            )

            if self.on_rejection_callback:
                self.on_rejection_callback(content_id)
