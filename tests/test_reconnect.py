"""
test_reconnect.py - Sprint 5 Stateful Disconnect & Reconnection Tests

Verifies:
  1. Player 1 ('Alice') and Player 2 ('Bob') connect and start a match.
  2. Player 1 makes a move (0,0) -> STATE_UPDATE delivered, turn switches to X.
  3. Player 1 abruptly disconnects -> server enters TEMPORARILY_DISCONNECTED,
     preserves board/scores/turn, and sends OPPONENT_DISCONNECTED to Player 2.
  4. Player 1 reconnects with the same player_id ('Alice') -> both receive
     STATE_RESUME with preserved board, scores, and active_turn.
  5. Match continues to completion (Alice wins with top row) and server
     updates persistent scores cleanly.
"""

import json
import os
import selectors
import socket
import sys
import threading
import time
import unittest

# Ensure repo root is importable when run directly or via unittest
REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

import server  # noqa: E402


def send_json(sock: socket.socket, msg: dict) -> None:
    """Send a newline-delimited JSON message over *sock*."""
    sock.sendall((json.dumps(msg) + "\n").encode("utf-8"))


def recv_json(sock: socket.socket, buf: bytearray) -> tuple[dict, bytearray]:
    """Receive one newline-delimited JSON message from *sock*."""
    sock.settimeout(3.0)
    while b"\n" not in buf:
        chunk = sock.recv(4096)
        if not chunk:
            raise EOFError("Connection closed before full message received")
        buf += chunk
    line, rest = buf.split(b"\n", 1)
    return json.loads(line.decode("utf-8")), bytearray(rest)


class TestStatefulReconnect(unittest.TestCase):
    """Integration test for Sprint 5 disconnect preservation and STATE_RESUME."""

    def setUp(self) -> None:
        self.srv = server.TicTacToeServer("127.0.0.1", 0)
        self.listen_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.listen_sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.listen_sock.bind(("127.0.0.1", 0))
        self.listen_sock.listen()
        self.listen_sock.setblocking(False)
        self.port = self.listen_sock.getsockname()[1]
        self.srv.sel.register(
            self.listen_sock,
            selectors.EVENT_READ,
            data="server",
        )

        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run_server, daemon=True)
        self._thread.start()

    def _run_server(self) -> None:
        while not self._stop.is_set():
            try:
                events = self.srv.sel.select(timeout=0.05)
            except OSError:
                break
            for key, _ in events:
                if key.data == "server":
                    self.srv._accept(self.listen_sock)
                else:
                    self.srv._handle_client(key.fileobj)
            if self.srv.state == server.STATE_PLAYER_TURN:
                self.srv._check_turn_timeout()
            elif self.srv.state == server.STATE_TEMPORARILY_DISCONNECTED:
                self.srv._check_disconnect_grace_timeout()

    def tearDown(self) -> None:
        self._stop.set()
        self._thread.join(timeout=2.0)
        try:
            self.srv.sel.close()
        except Exception:
            pass
        try:
            self.listen_sock.close()
        except Exception:
            pass

    def test_disconnect_preserve_and_resume_to_win(self) -> None:
        """Player 1 drops after a move, reconnects, receives STATE_RESUME, and wins."""
        ts = int(time.time())
        c1 = socket.create_connection(("127.0.0.1", self.port))
        c2 = socket.create_connection(("127.0.0.1", self.port))
        b1, b2 = bytearray(), bytearray()

        try:
            # 1. Both players connect
            send_json(c1, {"msg_type": "CONNECT", "player_id": "Alice", "timestamp": ts})
            msg, b1 = recv_json(c1, b1)
            self.assertEqual(msg["msg_type"], "LOBBY_WAIT")

            send_json(c2, {"msg_type": "CONNECT", "player_id": "Bob", "timestamp": ts})
            gs1, b1 = recv_json(c1, b1)
            gs2, b2 = recv_json(c2, b2)
            self.assertEqual(gs1["msg_type"], "GAME_START")
            self.assertEqual(gs1["role"], "O")
            self.assertEqual(gs2["msg_type"], "GAME_START")
            self.assertEqual(gs2["role"], "X")

            # 2. Player 1 (Alice, O) plays (0, 0)
            send_json(c1, {
                "msg_type": "MOVE",
                "player_id": "Alice",
                "payload": {"row": 0, "col": 0},
                "timestamp": ts,
            })
            su1, b1 = recv_json(c1, b1)
            su2, b2 = recv_json(c2, b2)
            self.assertEqual(su1["msg_type"], "STATE_UPDATE")
            self.assertEqual(su2["msg_type"], "STATE_UPDATE")
            time.sleep(0.05)
            self.assertEqual(self.srv.active_turn, "X")

            # 3. Player 1 abruptly disconnects -> TEMPORARILY_DISCONNECTED
            c1.close()
            notice, b2 = recv_json(c2, b2)
            self.assertEqual(notice["msg_type"], "OPPONENT_DISCONNECTED")
            self.assertEqual(self.srv.state, server.STATE_TEMPORARILY_DISCONNECTED)
            self.assertIn("Alice", self.srv.disconnected_players)
            self.assertEqual(self.srv.board[0][0], "O")
            self.assertEqual(self.srv.active_turn, "X")

            # 4. Player 1 reconnects with same player_id -> STATE_RESUME to both
            c1_new = socket.create_connection(("127.0.0.1", self.port))
            b1_new = bytearray()
            send_json(c1_new, {
                "msg_type": "CONNECT",
                "player_id": "Alice",
                "timestamp": int(time.time()),
            })

            res1, b1_new = recv_json(c1_new, b1_new)
            res2, b2 = recv_json(c2, b2)

            for res, expected_role in ((res1, "O"), (res2, "X")):
                self.assertEqual(res["type"], "STATE_RESUME")
                self.assertEqual(res["board"][0][0], "O")
                self.assertEqual(res["active_turn"], "X")
                self.assertEqual(res["role"], expected_role)
                self.assertEqual(res["players"], {"O": "Alice", "X": "Bob"})
                self.assertIn("Alice", res["scores"])
                self.assertIn("Bob", res["scores"])

            self.assertEqual(self.srv.state, server.STATE_PLAYER_TURN)
            self.assertEqual(self.srv.disconnected_players, {})

            # 5. Finish the match: Bob (1,1), Alice (0,1), Bob (2,2), Alice (0,2) -> Alice wins
            moves = [
                (c2, "Bob", 1, 1),
                (c1_new, "Alice", 0, 1),
                (c2, "Bob", 2, 2),
                (c1_new, "Alice", 0, 2),
            ]
            for sock, pid, r, c in moves:
                send_json(sock, {
                    "msg_type": "MOVE",
                    "player_id": pid,
                    "payload": {"row": r, "col": c},
                    "timestamp": int(time.time()),
                })
                u1, b1_new = recv_json(c1_new, b1_new)
                u2, b2 = recv_json(c2, b2)
                self.assertEqual(u1["msg_type"], "STATE_UPDATE")
                self.assertEqual(u2["msg_type"], "STATE_UPDATE")

            go1, b1_new = recv_json(c1_new, b1_new)
            go2, b2 = recv_json(c2, b2)
            self.assertEqual(go1["msg_type"], "GAME_OVER")
            self.assertEqual(go1["result"], "WIN")
            self.assertEqual(go2["msg_type"], "GAME_OVER")
            self.assertEqual(go2["result"], "LOSE")

            # Verify server-side score tracking persisted
            time.sleep(0.05)
            self.assertEqual(self.srv.scores["Alice"]["wins"], 1)
            self.assertEqual(self.srv.scores["Bob"]["losses"], 1)
            c1_new.close()
        finally:
            for s in (c1, c2):
                try:
                    s.close()
                except Exception:
                    pass


if __name__ == "__main__":
    unittest.main(verbosity=2)
