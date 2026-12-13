#!/usr/bin/env python3
"""Unit tests for the review classifier and the AI prompt builder.

No engine or server required: these check the pure helpers that decide move
labels and how much text is sent to the model.
"""
from __future__ import annotations

import sys
from pathlib import Path

import chess

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from botyarachess.ai import prompts
from botyarachess.engine import review

PASS: list[str] = []
FAIL: list[str] = []


def check(name: str, condition: bool, detail: str = "") -> None:
    (PASS if condition else FAIL).append(name)
    print(f"[{'OK ' if condition else 'FAIL'}] {name}" + (f" — {detail}" if detail and not condition else ""))


def classify(**overrides):
    args = dict(is_book=False, played_best=False, cpl=0, wpl=0, gap=None,
                sacrifice_pawns=0.0, mover_before=0.0, mover_after=0.0)
    args.update(overrides)
    return review._classify_ply(**args)


def main() -> int:
    # ------------------------------------------------------------ evaluation
    check("win_percent(0) = 50", abs(review.win_percent(0) - 50.0) < 1e-9)
    check("win_percent(+1000) > 95", review.win_percent(1000) > 95.0)
    check("win_percent(-1000) < 5", review.win_percent(-1000) < 5.0)
    check("move_accuracy(no drop) = 100", abs(review.move_accuracy(60.0, 60.0) - 100.0) < 0.01)
    check("move_accuracy(big drop) < 50",
          review.move_accuracy(75.0, 30.0) < 50.0)

    # ----------------------------------------------------------- categories
    check("book wins over everything",
          classify(is_book=True, played_best=True, wpl=50.0, mover_after=-3.0) == "book")
    check("equal best move -> best", classify(played_best=True) == "best")
    check("small win% drop -> best", classify(wpl=0.9) == "best")
    check("2 cp worse -> best", classify(cpl=2) == "best")
    check("win% drop 1.9 -> excellent", classify(wpl=1.9) == "excellent")
    check("win% drop 4 -> good", classify(wpl=4.0) == "good")

    check("sacrifice 2 pawns, +0.5 -> brilliant",
          classify(played_best=True, sacrifice_pawns=2.0, mover_after=0.5) == "brilliant")
    check("sacrifice 2 pawns, -0.2 -> great (not 'best')",
          classify(played_best=True, sacrifice_pawns=2.0, mover_after=-0.2) == "great")
    check("sacrifice 1 pawn -> not brilliant",
          classify(played_best=True, sacrifice_pawns=1.0, mover_after=1.0) == "best")

    check("stand-out move in winning position -> great",
          classify(played_best=True, gap=3.0, mover_before=8.0, mover_after=7.8) == "great")
    check("small engine gap -> best",
          classify(played_best=True, gap=0.5, mover_after=0.4) == "best")

    check("+2.0 -> +0.9 -> miss",
          classify(wpl=11.0, mover_before=2.0, mover_after=0.9) == "miss")
    check("+1.5 -> +0.6 stays a mistake",
          classify(wpl=11.7, mover_before=1.5, mover_after=0.6) == "mistake")
    check("+2.5 -> +0.5 -> miss",
          classify(wpl=24.0, mover_before=2.5, mover_after=0.5) == "miss")
    check("win% drop 9.9 -> inaccuracy",
          classify(wpl=9.9, mover_before=0.5, mover_after=-0.2) == "inaccuracy")
    check("win% drop 10.1 -> mistake",
          classify(wpl=10.1, mover_before=0.5, mover_after=-0.2) == "mistake")
    check("win% drop 25 -> blunder",
          classify(wpl=25.0, mover_before=-0.5, mover_after=-2.0) == "blunder")

    # ------------------------------------------------------------ prompt size
    board = chess.Board()
    text = prompts.legal_moves_text(board)
    check("legal moves list has UCI only", text.startswith("UCI: ") and "SAN:" not in text)
    check("legal moves list is complete", len(text.split("UCI: ", 1)[1].split(", ")) == len(list(board.legal_moves)))

    prompt = prompts.build_prompt(
        board, ai_color="white", username="Player", san_history=["e2e4", "e7e5"],
        last_move_san="e7e5", player_message=None, lang="en",
        persona_key="coach", persona_custom="",
    )
    check("prompt keeps reply format", "MOVE:" in prompt and "CHAT:" in prompt)
    check("prompt has no SAN list", "SAN:" not in prompt)

    long_history = [f"x{i:03d}" for i in range(120)]
    prompt = prompts.build_prompt(
        board, ai_color="white", username="Player", san_history=long_history,
        last_move_san=long_history[-1], player_message=None, lang="en",
        persona_key="coach", persona_custom="",
    )
    check("long history is truncated",
          prompt.count("…") == 1 and long_history[0] not in prompt
          and long_history[-1] in prompt)

    print(f"\n{len(PASS)} passed, {len(FAIL)} failed")
    if FAIL:
        print("FAILED:", ", ".join(FAIL))
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
