import asyncio
from types import SimpleNamespace
from aiogram.types import Message


def _mk_message(text, chat_type, chat_id, user_id, bot):
    m = Message.model_construct(
        message_id=1,
        date=0,
        chat=SimpleNamespace(id=chat_id, type=chat_type),
        from_user=SimpleNamespace(id=user_id, is_bot=False, first_name="Test"),
        text=text,
    )
    sent = []

    async def _answer(txt, *a, **k):
        sent.append(txt)
    object.__setattr__(m, "answer", _answer)
    object.__setattr__(m, "_sent", sent)
    return m


class FakeBot:
    def __init__(self, member_status="member", admins=None):
        self._status = member_status
        self._admins = set(admins or [])

    async def get_chat_member(self, chat_id, user_id):
        return SimpleNamespace(status=self._status)

    async def get_chat_administrators(self, chat_id):
        return [SimpleNamespace(user=SimpleNamespace(id=u)) for u in self._admins]


def _run(coro):
    return asyncio.run(coro)


class TestMembershipGateway:
    """The outer-middleware gateway must let club members through and answer
    non-members with the closed-club intro only."""

    def _call(self, bot, chat_type, chat_id, user_id, text="/start", allowed=None):
        import bot as bot_mod
        bot_mod.CHAT_ID = -100
        bot_mod.ALLOWED_USER_IDS = allowed if allowed is not None else set()
        calls = []

        async def handler(event, data):
            calls.append("reached")
        m = _mk_message(text, chat_type, chat_id, user_id, bot)
        _run(bot_mod.membership_guard(handler, m, {"bot": bot}))
        return calls, m

    def test_in_club_chat_passes_through(self):
        bot = FakeBot(member_status="left")  # status irrelevant inside chat
        calls, m = self._call(bot, "group", -100, 7)
        assert calls == ["reached"]
        assert m._sent == []

    def test_member_in_private_passes_through(self):
        bot = FakeBot(member_status="member")
        calls, m = self._call(bot, "private", 7, 7)
        assert calls == ["reached"]
        assert m._sent == []

    def test_non_member_in_private_gets_intro_only(self):
        bot = FakeBot(member_status="left")
        calls, m = self._call(bot, "private", 999, 999, text="/my-history")
        assert calls == []            # handler never reached
        assert len(m._sent) == 1
        assert "клуба" in m._sent[0]

    def test_allowed_user_id_bypasses_api(self):
        bot = FakeBot(member_status="left")
        calls, m = self._call(bot, "private", 555, 555, allowed={555})
        assert calls == ["reached"]


class TestRoleSplitStart:
    """Admin sees the settings block in private; a member never sees admin
    commands, and the admin block is gated on private+admin."""

    def _call(self, bot, chat_type, chat_id, user_id):
        import bot as bot_mod
        bot_mod.CHAT_ID = -100
        bot_mod.ALLOWED_USER_IDS = set()
        m = _mk_message("/start", chat_type, chat_id, user_id, bot)
        _run(bot_mod.cmd_start(m, bot))
        return m

    def test_admin_private_sees_settings(self):
        bot = FakeBot(member_status="creator", admins=[42])
        m = self._call(bot, "private", 42, 42)
        assert "/schedule" in m._sent[0]

    def test_member_group_sees_only_participant_hint(self):
        bot = FakeBot(member_status="member", admins=[])
        m = self._call(bot, "group", -100, 7)
        assert "/schedule" not in m._sent[0]
        assert "my-history" in m._sent[0]

    def test_admin_in_group_does_not_see_settings(self):
        bot = FakeBot(member_status="administrator", admins=[42])
        m = self._call(bot, "group", -100, 42)
        # admin in the group must NOT get the private settings block
        assert "/schedule" not in m._sent[0]
