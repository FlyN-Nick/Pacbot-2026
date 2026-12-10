import contextlib
import io
import unittest
from pathlib import Path
from unittest.mock import patch

import pacbotClient


class CheckpointArgumentTests(unittest.TestCase):
    def test_rl_defaults_to_exp20_and_mac_budget(self):
        args = pacbotClient.parse_args(["--strategy", "rl"])
        self.assertEqual(args.checkpoint, pacbotClient.DEFAULT_CHECKPOINT)
        self.assertEqual(args.search, pacbotClient.DEFAULT_DQN_SEARCH)

    def test_dqn_is_the_old_name_for_rl(self):
        old = pacbotClient.parse_args(["--strategy", "dqn"])
        self.assertEqual(old.strategy, "rl")
        self.assertEqual(vars(old), vars(pacbotClient.parse_args(["--strategy", "rl"])))

    def test_astar_does_not_require_checkpoint(self):
        args = pacbotClient.parse_args(["--strategy", "astar"])
        self.assertIsNone(args.checkpoint)
        self.assertEqual(args.search, "off")

    def test_hybrid_defaults_to_exp20_and_mac_budget(self):
        args = pacbotClient.parse_args(["--strategy", "hybrid"])
        self.assertEqual(args.checkpoint, pacbotClient.DEFAULT_CHECKPOINT)
        self.assertEqual(args.search, pacbotClient.DEFAULT_DQN_SEARCH)

    def test_model_names_a_best_checkpoint(self):
        for name, folder in (("exp20", "exp20-az-graph-fresh"), ("exp25", "exp25-az-graph-ft-lat8")):
            with self.subTest(model=name):
                args = pacbotClient.parse_args(["--strategy", "rl", "--model", name])
                self.assertEqual(Path(args.checkpoint).parent.name, folder)
                self.assertTrue(Path(args.checkpoint).is_file(), args.checkpoint)
                self.assertEqual(args.search, pacbotClient.DEFAULT_DQN_SEARCH)
        self.assertEqual(pacbotClient.MODELS["exp20"], pacbotClient.DEFAULT_CHECKPOINT)
        self.assertIsNone(pacbotClient.parse_args(["--strategy", "rl"]).model)

    def test_model_conflicts(self):
        for argv in (["--strategy", "rl", "--model", "exp25", "--checkpoint", "x.pt"],
                     ["--model", "exp25"], ["--strategy", "rl", "--model", "exp99"]):
            with self.subTest(argv=argv), contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                pacbotClient.parse_args(argv)

    def test_explicit_checkpoint_and_search_override_defaults(self):
        args = pacbotClient.parse_args(["--strategy", "rl", "--checkpoint", "custom.pt", "--search", "off"])
        self.assertEqual(args.checkpoint, "custom.pt")
        self.assertEqual(args.search, "off")


if __name__ == "__main__":
    unittest.main()
