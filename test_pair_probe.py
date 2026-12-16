#!/usr/bin/env python3
"""La prueba de par no cierra si la moneda ya tiene posición. Sin red."""
import unittest

from seg_live.pair_probe import (
    ProbeAbort,
    assert_flat,
    exit_bodies,
    open_on_coin,
    parse_coins,
    prepare,
    prepare_many,
    redact_text,
    resolve_pair,
)


def pos(coin, size=1.0, side_name="short"):
    return {"coin": coin, "size": size, "side_name": side_name, "entry_px": 1.0}


class AbortTests(unittest.TestCase):
    def test_open_position_on_that_coin_aborts(self):
        self.assertTrue(open_on_coin([pos("BTC")], "BTC"))
        with self.assertRaises(ProbeAbort) as caught:
            assert_flat([pos("BTC", size=0.5)], "BTC")
        self.assertIn("BTC", str(caught.exception))
        self.assertIn("no se envía", str(caught.exception))

    def test_another_coin_or_a_flat_book_does_not_abort(self):
        assert_flat([pos("ETH")], "BTC")
        assert_flat([], "BTC")
        assert_flat([pos("BTC", size=0)], "BTC")
        self.assertFalse(open_on_coin([pos("ETH")], "BTC"))

    def test_comma_list_checks_each_coin_and_still_sends_the_flat_ones(self):
        self.assertEqual(parse_coins("BTC,AVAX,NEAR,MEME"), ["BTC", "AVAX", "NEAR", "MEME"])
        self.assertEqual(parse_coins(" BTC, AVAX "), ["BTC", "AVAX"])
        codes = {
            coin: {"exit_long": f"L-{coin}", "exit_short": f"S-{coin}"}
            for coin in ("BTC", "AVAX", "NEAR", "MEME")
        }
        pair_codes = {coin: f"{coin}-USDC" for coin in codes}
        ready, aborts = prepare_many(
            [pos("AVAX", size=2)],
            coins="BTC,AVAX,NEAR,MEME",
            pair_field="pair",
            pair_value="",
            codes=codes,
            pair_codes=pair_codes,
        )
        self.assertEqual([row[0] for row in ready], ["BTC", "NEAR", "MEME"])
        self.assertEqual(len(aborts), 1)
        self.assertIn("AVAX", aborts[0])
        self.assertIn("no se envía", aborts[0])
        for name, pair, bodies in ready:
            self.assertEqual(pair, f"{name}-USDC")
            self.assertEqual(len(bodies), 2)
            self.assertTrue(all(body["reduceOnly"] is True for body in bodies))

    def test_prepare_refuses_when_the_coin_is_open(self):
        codes = {"BTC": {"exit_long": "SECRETO-L", "exit_short": "SECRETO-S"}}
        with self.assertRaises(ProbeAbort):
            prepare(
                [pos("BTC")],
                coin="BTC",
                pair_field="pair",
                pair_value="",
                codes=codes,
                pair_codes={"BTC": "BTC-USDC"},
            )

    def test_two_exits_carry_the_pair_and_nothing_else(self):
        bodies = exit_bodies("SECRETO-L", "SECRETO-S", "pair", "BTC-USDC")
        self.assertEqual(len(bodies), 2)
        self.assertEqual(bodies[0]["code"], "SECRETO-L")
        self.assertEqual(bodies[1]["code"], "SECRETO-S")
        for body in bodies:
            self.assertEqual(body["pair"], "BTC-USDC")
            self.assertIs(body["reduceOnly"], True)
            self.assertEqual(set(body), {"code", "pair", "reduceOnly"})
        custom = exit_bodies("L", "S", "symbol", "KPEPE-USDC")
        self.assertEqual(custom[0]["symbol"], "KPEPE-USDC")
        self.assertNotIn("pair", custom[0])

    def test_empty_pair_value_uses_the_engine_map(self):
        self.assertEqual(resolve_pair("kPEPE", "", {"kPEPE": "KPEPE-USDC"}), "KPEPE-USDC")
        self.assertEqual(resolve_pair("BTC", "  ", {"BTC": "BTC-USDC"}), "BTC-USDC")
        self.assertEqual(resolve_pair("BTC", "USDC-BTC", {"BTC": "BTC-USDC"}), "USDC-BTC")

    def test_response_does_not_keep_the_code(self):
        secret = "ENTER-LONG_HYPERLIQUID_MULTIPLE-PAIRS_BOT_1H_" + "ab" * 8
        text = redact_text(f'{{"error":"unknown {secret}"}}', [secret])
        self.assertNotIn(secret, text)
        self.assertNotIn("MULTIPLE-PAIRS", text)
        self.assertIn("***", text)


if __name__ == "__main__":
    unittest.main()
