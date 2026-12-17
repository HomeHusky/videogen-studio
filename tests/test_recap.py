import unittest
from unittest.mock import patch

import httpx
from fastapi import HTTPException

from app.recap import Draft, make_draft, popular, rank_clips


class RecapTests(unittest.TestCase):
    source = "小猫骑着摩托车穿过市场，公鸡追上来却踩到了香蕉皮。"

    def test_rank(self):
        rows = [dict(bvid=bv, title="猫", duration=30, stat={"view": n})
                for bv, n in [("BV1234567890", 50), ("BV1234567891", 150), ("bad", 300)]]
        self.assertEqual([c["views"] for c in rank_clips(rows)], [150, 50])

    @patch("app.recap.httpx.get", side_effect=httpx.ConnectError("blocked"))
    def test_offline(self, get):
        with self.assertRaises(HTTPException) as ctx:
            popular()
        self.assertEqual(ctx.exception.status_code, 502)

    @patch("app.recap.complete_with_pool")
    def test_draft(self, ai):
        ai.return_value = ('{"title":"Mèo","script":"Mèo chạy.","shots":["cat","market","hen"]}', "", "")
        data = make_draft(Draft(source=self.source, seconds=30), {})
        self.assertEqual(data["brief"], "cat\nmarket\nhen")
        self.assertEqual(ai.call_args.args[2], self.source)

    @patch("app.recap.complete_with_pool")
    def test_missing_shots(self, ai):
        ai.return_value = ('{"title":"Mèo","script":"Mèo chạy."}', "", "")
        with self.assertRaises(ValueError):
            make_draft(Draft(source=self.source, seconds=30), {})

    @patch("app.recap.complete_with_pool")
    def test_link_only(self, ai):
        with self.assertRaises(ValueError):
            make_draft(Draft(source="https://www.bilibili.com/video/BV1234567890/", seconds=20), {})
        ai.assert_not_called()
