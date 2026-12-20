"""Read-only guard.

Every request Telethon sends to Telegram, from any part of the library and to
any data centre, passes through MTProtoSender.send. This module replaces that
method with a check against a fixed whitelist: login, reading chats and
messages, and downloading files. Anything else (sending, editing, deleting,
joining, marking as read, changing settings...) is refused before it leaves the
computer and reported to the log.
"""
from __future__ import annotations

import logging

from telethon.network.mtprotosender import MTProtoSender
from telethon.tl import functions as F

log = logging.getLogger("tgsaver.guard")

# Wrappers that only carry another request inside them.
_WRAPPERS = (
    F.InvokeWithLayerRequest,
    F.InitConnectionRequest,
    F.InvokeWithoutUpdatesRequest,
)

ALLOWED = frozenset(
    cls.__name__
    for cls in (
        # connection housekeeping
        F.PingRequest,
        F.PingDelayDisconnectRequest,
        F.help.GetConfigRequest,
        F.help.GetNearestDcRequest,
        F.help.GetCdnConfigRequest,          # big files served through Telegram's CDN
        # login / logout of this app's own session
        F.auth.SendCodeRequest,
        F.auth.ResendCodeRequest,
        F.auth.SignInRequest,
        F.auth.CheckPasswordRequest,
        F.auth.ExportLoginTokenRequest,
        F.auth.ImportLoginTokenRequest,
        F.auth.ExportAuthorizationRequest,   # needed to download from other DCs
        F.auth.ImportAuthorizationRequest,
        F.auth.LogOutRequest,
        F.account.GetPasswordRequest,
        # update stream (read-only; QR login needs it)
        F.updates.GetStateRequest,
        F.updates.GetDifferenceRequest,
        F.updates.GetChannelDifferenceRequest,
        # reading
        F.users.GetUsersRequest,
        F.users.GetFullUserRequest,
        F.contacts.ResolveUsernameRequest,
        F.messages.GetDialogsRequest,
        F.messages.GetPeerDialogsRequest,
        F.messages.GetPinnedDialogsRequest,
        F.messages.GetHistoryRequest,
        F.messages.SearchRequest,
        F.messages.GetMessagesRequest,
        F.messages.GetChatsRequest,
        F.messages.GetFullChatRequest,
        F.channels.GetChannelsRequest,
        F.channels.GetMessagesRequest,
        F.channels.GetFullChannelRequest,
        # downloading
        F.upload.GetFileRequest,
        F.upload.GetCdnFileRequest,
        F.upload.ReuploadCdnFileRequest,
        F.upload.GetCdnFileHashesRequest,
        F.upload.GetFileHashesRequest,
    )
)


class ReadOnlyViolation(PermissionError):
    """A request outside the whitelist was stopped before being sent."""


def _innermost(req):
    while isinstance(req, _WRAPPERS):
        req = req.query
    return req


def check(request) -> None:
    reqs = request if isinstance(request, (list, tuple)) else [request]
    for r in reqs:
        name = type(_innermost(r)).__name__
        if name not in ALLOWED:
            log.error("BLOCKED request %s (read-only mode)", name)
            raise ReadOnlyViolation(f"Запрос {name} заблокирован режимом «только чтение»")


_original_send = MTProtoSender.send
_installed = False


def install() -> None:
    global _installed
    if _installed:
        return

    def guarded_send(self, request, ordered=False):
        check(request)
        return _original_send(self, request, ordered=ordered)

    MTProtoSender.send = guarded_send
    _installed = True
    log.info("Read-only guard active: %d request types allowed", len(ALLOWED))
