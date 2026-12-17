import os
import struct
import unittest
import wave

from mrcplus.quest import MRCPlusStreamReceiver

SOUNDS = os.path.join(os.path.dirname(__file__), "..", "mrcplus", "assets", "sounds")


class HeadsetSoundTests(unittest.TestCase):
    def _receiver(self):
        r = MRCPlusStreamReceiver.__new__(MRCPlusStreamReceiver)
        r.sent = []
        r._send = r.sent.append
        return r

    def _parse(self, msgs):
        out = []
        for m in msgs:
            self.assertEqual(m[:4], b"MRCM")
            typ, _flags, ln = struct.unpack_from("<BBH", m, 4)
            self.assertEqual(len(m), 8 + ln)  # the mod's parser relies on the exact length
            out.append((typ, m[8:]))
        return out

    def test_every_sound_is_sent_as_begin_chunks_play(self):
        for name in ("welcome", "complete", "done"):
            r = self._receiver()
            r.send_sound(name)
            msgs = self._parse(r.sent)
            self.assertEqual(msgs[0][0], 8)
            with wave.open(os.path.join(SOUNDS, f"{name}.wav")) as w:
                self.assertEqual(struct.unpack("<I", msgs[0][1])[0], w.getframerate())
                pcm = w.readframes(w.getnframes())
            self.assertEqual(msgs[-1], (10, b""))
            chunks = [p for t, p in msgs[1:-1]]
            self.assertTrue(all(t == 9 for t, _ in msgs[1:-1]))
            self.assertTrue(all(len(c) <= 60000 for c in chunks))
            self.assertEqual(b"".join(chunks), pcm)

    def test_overlay_steps(self):
        r = self._receiver()
        for step in ("begin", "complete", "end"):
            r.send_overlay(step)
        self.assertEqual([t for t, _ in self._parse(r.sent)], [5, 11, 7])


if __name__ == "__main__":
    unittest.main()
