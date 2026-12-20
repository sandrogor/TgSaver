import unittest

from telethon.tl import functions as F

from tgsaver import guard


class GuardTest(unittest.TestCase):
    def test_blocks_writes(self):
        for req in (
            F.messages.SendMessageRequest(peer="me", message="x"),
            F.messages.DeleteMessagesRequest(id=[1]),
            F.messages.ReadHistoryRequest(peer="me", max_id=0),
            F.channels.JoinChannelRequest(channel="x"),
            F.messages.ImportChatInviteRequest(hash="x"),
        ):
            with self.assertRaises(guard.ReadOnlyViolation):
                guard.check(F.InvokeWithLayerRequest(1, req))

    def test_allows_reads(self):
        guard.check(F.upload.GetFileRequest(location=None, offset=0, limit=4096))
        guard.check(F.help.GetConfigRequest())


if __name__ == "__main__":
    unittest.main()
