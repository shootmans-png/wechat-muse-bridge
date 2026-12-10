import json, os, sys, unittest
sys.path.insert(0, os.path.expanduser("~/workspace/wechat-bridge"))
from bridge_common import original_display
class TestCommon(unittest.TestCase):
    def test_voice_display(self):
        self.assertEqual(original_display({"text": "[voice transcription] 你好"}), "你好（语音）")
    def test_text_display(self):
        self.assertEqual(original_display({"text": "hello"}), "hello")
    def test_empty(self):
        self.assertEqual(original_display({}), "")
if __name__ == "__main__":
    unittest.main()
