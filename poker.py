"""
Texas Hold'em No-Limit — LAN MVP
================================
Lance simplement :  python poker.py
Pré-requis      :  pip install "uvicorn[standard]" fastapi treys websockets
"""

import asyncio
import json
import random
import secrets
import socket
import string
import time
import uuid
from dataclasses import dataclass, field
from typing import Optional

from fastapi import FastAPI, WebSocket, WebSocketDisconnect, HTTPException
from fastapi.responses import HTMLResponse, RedirectResponse, JSONResponse
from fastapi.requests import Request
import uvicorn

try:
    import websockets  # noqa: F401
except ImportError:
    print("ERREUR : pip install 'uvicorn[standard]' websockets")
    raise SystemExit(1)

from treys import Card as TCard, Evaluator as TEvaluator

# ---------------------------------------------------------------------------
# CONSTANTES
# ---------------------------------------------------------------------------
DEFAULT_STARTING_STACK = 1000
DEFAULT_BLIND_STRUCTURE = [
    (10, 20, 600),
    (15, 30, 600),
    (25, 50, 600),
    (50, 100, 600),
    (75, 150, 600),
    (100, 200, 0),
]

MAX_PLAYERS = 9
MIN_PLAYERS = 2
AUTO_NEXT_HAND_DELAY = 4.0
VICTORY_SCREEN_DURATION = 8.0
LEADERBOARD_DURATION = 8.0

SESSION_CODE = "".join(random.choices(string.ascii_uppercase, k=4))

SUITS = ["s", "h", "d", "c"]
RANKS = ["2", "3", "4", "5", "6", "7", "8", "9", "T", "J", "Q", "K", "A"]


def make_deck() -> list[str]:
    deck = [r + s for r in RANKS for s in SUITS]
    random.shuffle(deck)
    return deck


def card_pretty(c: str) -> str:
    suit_map = {"s": "♠", "h": "♥", "d": "♦", "c": "♣"}
    return c[0] + suit_map[c[1]]


_evaluator = TEvaluator()


def evaluate_hand(hole: list[str], board: list[str]) -> tuple[int, str]:
    if len(hole) + len(board) < 5:
        return 9999, "Incomplet"
    board_t = [TCard.new(c) for c in board]
    hole_t = [TCard.new(c) for c in hole]
    score = _evaluator.evaluate(board_t, hole_t)
    cls = _evaluator.get_rank_class(score)
    desc = _evaluator.class_to_string(cls)
    return score, desc


# ---------------------------------------------------------------------------
# MODÈLES
# ---------------------------------------------------------------------------
@dataclass
class Player:
    pid: str
    name: str
    token: str
    seat: int
    stack: int = DEFAULT_STARTING_STACK
    hole: list[str] = field(default_factory=list)
    current_bet: int = 0
    total_bet_hand: int = 0
    folded: bool = False
    all_in: bool = False
    has_acted: bool = False
    connected: bool = True
    sitting_out: bool = False
    last_action: str = ""
    stack_before_hand: int = 0
    total_buyins: int = 0
    rebuys: int = 0
    hands_won: int = 0
    peak_stack: int = 0

    def reset_for_hand(self):
        self.hole = []
        self.current_bet = 0
        self.total_bet_hand = 0
        self.folded = False
        self.all_in = False
        self.has_acted = False
        self.last_action = ""
        self.stack_before_hand = self.stack

    def reset_for_street(self):
        self.current_bet = 0
        self.has_acted = False
        if self.last_action in ("CHECK", "CALL"):
            self.last_action = ""


@dataclass
class RebuyRequest:
    pid: str
    requested_at: float
    votes_yes: set[str] = field(default_factory=set)
    votes_no: set[str] = field(default_factory=set)
    resolved: bool = False
    accepted: bool = False
    eligible_voters: set[str] = field(default_factory=set)


# ---------------------------------------------------------------------------
# JEU
# ---------------------------------------------------------------------------
class Game:
    def __init__(self):
        self.players: dict[str, Player] = {}
        self.seat_order: list[str] = []
        self.phase: str = "waiting"
        self.deck: list[str] = []
        self.board: list[str] = []
        self.pot: int = 0
        self.current_bet: int = 0
        self.min_raise: int = 0
        self.dealer_idx: int = 0
        self.sb_idx: int = 0
        self.bb_idx: int = 0
        self.to_act_idx: int = 0
        self.last_aggressor_idx: Optional[int] = None
        self.history: list[str] = []
        self.hand_number: int = 0
        self.last_winners: list[dict] = []
        self.last_hand_results: dict[str, dict] = {}
        self.lock = asyncio.Lock()

        self.starting_stack = DEFAULT_STARTING_STACK
        self.blind_structure = list(DEFAULT_BLIND_STRUCTURE)
        self.blind_level = 0
        self.blind_level_started_at = 0.0
        self.configured = False

        self.pending_collect: list[dict] = []
        self.auto_next_at: Optional[float] = None

        self.rebuy_requests: dict[str, RebuyRequest] = {}
        self.tournament_winner_pid: Optional[str] = None
        self.victory_until: Optional[float] = None
        self.leaderboard_until: Optional[float] = None
        self.final_leaderboard: list[dict] = []
        self.tournament_number: int = 1

    # =======================================================================
    # Helpers
    # =======================================================================
    @property
    def small_blind(self) -> int: return self.blind_structure[self.blind_level][0]
    @property
    def big_blind(self) -> int: return self.blind_structure[self.blind_level][1]

    def maybe_advance_blinds(self):
        if self.blind_level >= len(self.blind_structure) - 1: return
        duration = self.blind_structure[self.blind_level][2]
        if duration <= 0: return
        if time.time() - self.blind_level_started_at >= duration:
            self.blind_level += 1
            self.blind_level_started_at = time.time()
            sb, bb, _ = self.blind_structure[self.blind_level]
            self.log(f"Blinds montent : {sb}/{bb}")

    def next_blind_in(self) -> Optional[int]:
        if self.blind_level >= len(self.blind_structure) - 1: return None
        duration = self.blind_structure[self.blind_level][2]
        if duration <= 0: return None
        return max(0, int(duration - (time.time() - self.blind_level_started_at)))

    def log(self, msg: str):
        self.history.append(msg)
        self.history = self.history[-40:]

    def in_hand_phase(self) -> bool:
        return self.phase in ("preflop", "flop", "turn", "river")

    def active_pids(self) -> list[str]:
        return [pid for pid in self.seat_order
                if not self.players[pid].folded and not self.players[pid].sitting_out]

    def can_act_pids(self) -> list[str]:
        return [pid for pid in self.active_pids() if not self.players[pid].all_in]

    def next_idx(self, idx: int, eligible: list[str]) -> int:
        n = len(self.seat_order)
        if n == 0: return 0
        for i in range(1, n + 1):
            cand = (idx + i) % n
            if self.seat_order[cand] in eligible:
                return cand
        return idx

    def add_player(self, name: str) -> Player:
        if len(self.players) >= MAX_PLAYERS: raise ValueError("Table pleine")
        if not name.strip(): raise ValueError("Pseudo vide")
        pid = uuid.uuid4().hex[:8]
        token = secrets.token_urlsafe(16)
        used_seats = {p.seat for p in self.players.values()}
        seat = next(i for i in range(MAX_PLAYERS) if i not in used_seats)
        stack = self.starting_stack if self.configured else DEFAULT_STARTING_STACK
        p = Player(pid=pid, name=name.strip(), token=token, seat=seat,
                   stack=stack, total_buyins=1, peak_stack=stack)
        self.players[pid] = p
        self.seat_order = sorted(self.players.keys(), key=lambda x: self.players[x].seat)
        self.log(f"{p.name} rejoint la table.")
        return p

    def remove_player(self, pid: str):
        if pid not in self.players: return
        name = self.players[pid].name
        del self.players[pid]
        self.seat_order = [p for p in self.seat_order if p != pid]
        self.log(f"{name} quitte la table.")
        self.rebuy_requests.pop(pid, None)
        for req in self.rebuy_requests.values():
            req.votes_yes.discard(pid)
            req.votes_no.discard(pid)
            req.eligible_voters.discard(pid)

    # =======================================================================
    # Rebuy
    # =======================================================================
    def request_rebuy(self, pid: str) -> tuple[bool, str]:
        if pid not in self.players: return False, "Joueur inconnu."
        p = self.players[pid]
        if p.stack > 0: return False, "Tu as encore des jetons."
        if self.in_hand_phase() and p.total_bet_hand > 0:
            return False, "Attends la fin de la main."
        if pid in self.rebuy_requests and not self.rebuy_requests[pid].resolved:
            return False, "Demande déjà en cours."
        voters = {q for q in self.players
                  if q != pid and self.players[q].stack > 0 and not self.players[q].sitting_out}
        if len(voters) == 1:
            p.sitting_out = True
            self.log(f"Rebuy de {p.name} refusé (un seul joueur en lice).")
            return True, "Rebuy refusé : un seul joueur en lice."
        if not voters:
            self._apply_rebuy(pid, auto=True)
            return True, "Rebuy auto-accepté (aucun votant)."
        req = RebuyRequest(pid=pid, requested_at=time.time(), eligible_voters=voters)
        self.rebuy_requests[pid] = req
        self.log(f"{p.name} demande un rebuy ({self.starting_stack} jetons).")
        return True, "Demande envoyée."

    def vote_rebuy(self, target_pid: str, voter_pid: str, yes: bool) -> tuple[bool, str]:
        req = self.rebuy_requests.get(target_pid)
        if not req or req.resolved: return False, "Aucune demande active."
        if voter_pid not in req.eligible_voters: return False, "Tu ne peux pas voter."
        req.votes_yes.discard(voter_pid)
        req.votes_no.discard(voter_pid)
        if yes: req.votes_yes.add(voter_pid)
        else: req.votes_no.add(voter_pid)
        self._maybe_resolve_rebuy(req)
        return True, "Vote enregistré."

    def _maybe_resolve_rebuy(self, req: RebuyRequest):
        total = len(req.eligible_voters)
        majority = total // 2 + 1
        if len(req.votes_yes) >= majority:
            req.resolved = True; req.accepted = True
            self._apply_rebuy(req.pid)
        elif len(req.votes_no) >= majority:
            req.resolved = True; req.accepted = False
            p = self.players.get(req.pid)
            if p:
                self.log(f"Rebuy de {p.name} REFUSÉ.")
                p.sitting_out = True

    def _resolve_all_pending_rebuys_at_hand_end(self):
        for req in list(self.rebuy_requests.values()):
            if req.resolved: continue
            total = len(req.eligible_voters)
            majority = total // 2 + 1
            if len(req.votes_yes) >= majority:
                req.resolved = True; req.accepted = True
                self._apply_rebuy(req.pid)
            else:
                req.resolved = True; req.accepted = False
                p = self.players.get(req.pid)
                if p:
                    self.log(f"Rebuy de {p.name} refusé (vote insuffisant).")
                    p.sitting_out = True

    def _apply_rebuy(self, pid: str, auto: bool = False):
        p = self.players.get(pid)
        if not p: return
        p.stack = self.starting_stack
        p.rebuys += 1
        p.total_buyins += 1
        p.sitting_out = False
        p.peak_stack = max(p.peak_stack, p.stack)
        tag = " (auto)" if auto else ""
        self.log(f"{p.name} fait un rebuy de {self.starting_stack}{tag}.")

    def has_pending_rebuys(self) -> bool:
        return any(not r.resolved for r in self.rebuy_requests.values())

    def has_broke_undecided(self) -> bool:
        for pid, p in self.players.items():
            if p.stack == 0 and not p.sitting_out:
                if pid in self.rebuy_requests and not self.rebuy_requests[pid].resolved:
                    return True
                if pid not in self.rebuy_requests:
                    return True
        return False

    # =======================================================================
    # Fin de partie
    # =======================================================================
    def check_tournament_end(self) -> bool:
        if self.phase in ("victory", "leaderboard"):
            return False
        if self.in_hand_phase():
            return False
        if self.hand_number == 0:
            return False
        alive = [p for p in self.players.values() if p.stack > 0]
        pending_targets = {pid for pid, req in self.rebuy_requests.items() if not req.resolved}
        contenders = [p for p in self.players.values()
                      if p.stack > 0 or p.pid in pending_targets]
        if len(contenders) <= 1 and len(self.players) >= 2:
            if alive:
                self.tournament_winner_pid = alive[0].pid
            return True
        return False

    def trigger_victory(self):
        if not self.tournament_winner_pid:
            alive = [pid for pid, p in self.players.items() if p.stack > 0]
            if alive: self.tournament_winner_pid = alive[0]
            else: return

        self.phase = "victory"
        self.victory_until = time.time() + VICTORY_SCREEN_DURATION
        self.auto_next_at = None
        self.pending_collect = []
        self.last_winners = []
        
        sorted_players = sorted(
            self.players.values(),
            key=lambda p: (p.stack, p.peak_stack, p.hands_won),
            reverse=True
        )
        self.final_leaderboard = [{
            "pid": p.pid, "name": p.name, "stack": p.stack,
            "rebuys": p.rebuys, "peak_stack": p.peak_stack,
            "hands_won": p.hands_won, "is_winner": p.pid == self.tournament_winner_pid,
        } for p in sorted_players]
        
        winner_name = self.players[self.tournament_winner_pid].name
        self.log(f"🏆 VICTOIRE : {winner_name}")

    def restart_tournament(self):
        self.tournament_number += 1
        for p in self.players.values():
            p.stack = self.starting_stack
            p.hole = []; p.current_bet = 0; p.total_bet_hand = 0
            p.folded = False; p.all_in = False; p.has_acted = False
            p.last_action = ""; p.stack_before_hand = 0
            p.sitting_out = False
            p.total_buyins = 1; p.rebuys = 0; p.hands_won = 0
            p.peak_stack = self.starting_stack
        self.phase = "waiting"
        self.hand_number = 0
        self.board = []; self.pot = 0; self.deck = []
        self.last_winners = []; self.last_hand_results = {}
        self.pending_collect = []
        self.rebuy_requests = {}
        self.tournament_winner_pid = None
        self.victory_until = None; self.leaderboard_until = None
        self.final_leaderboard = []
        self.blind_level = 0
        self.blind_level_started_at = time.time()
        self.auto_next_at = None
        self.log(f"=== Nouvelle partie #{self.tournament_number} ===")

    # =======================================================================
    # Démarrage de main
    # =======================================================================
    def start_hand(self) -> bool:
        if self.phase in ("victory", "leaderboard"): return False
        if self.has_pending_rebuys() or self.has_broke_undecided():
            return False
        self.maybe_advance_blinds()
        eligible = [pid for pid, p in self.players.items()
                    if p.stack > 0 and not p.sitting_out]
        if len(eligible) < MIN_PLAYERS:
            return False

        self.hand_number += 1
        self.deck = make_deck()
        self.board = []
        self.pot = 0
        self.current_bet = 0
        self.min_raise = self.big_blind
        self.last_winners = []
        self.last_hand_results = {}
        self.pending_collect = []
        self.auto_next_at = None
        for p in self.players.values():
            p.reset_for_hand()
            if p.stack <= 0:
                p.sitting_out = True

        if self.hand_number > 1:
            self.dealer_idx = self.next_idx(
                self.dealer_idx, [pid for pid in self.seat_order if pid in eligible])
        else:
            self.dealer_idx = next(i for i, pid in enumerate(self.seat_order) if pid in eligible)

        elig_set = set(eligible)
        n_elig = len(eligible)

        if n_elig == 2:
            sb_idx = self.dealer_idx
            bb_idx = self.next_idx(sb_idx, [pid for pid in self.seat_order if pid in elig_set])
        else:
            sb_idx = self.next_idx(self.dealer_idx, [pid for pid in self.seat_order if pid in elig_set])
            bb_idx = self.next_idx(sb_idx, [pid for pid in self.seat_order if pid in elig_set])
        self.sb_idx = sb_idx
        self.bb_idx = bb_idx

        self._post_blind(sb_idx, self.small_blind, "SB")
        self._post_blind(bb_idx, self.big_blind, "BB")
        self.current_bet = self.big_blind
        self.min_raise = self.big_blind

        for _ in range(2):
            for pid in self.seat_order:
                if pid in elig_set:
                    self.players[pid].hole.append(self.deck.pop())

        self.phase = "preflop"
        actors = self.can_act_pids()
        if actors:
            self.to_act_idx = self.next_idx(bb_idx, actors)
        self.last_aggressor_idx = bb_idx
        self.log(f"--- Main #{self.hand_number} (blinds {self.small_blind}/{self.big_blind}) ---")
        self._maybe_run_out_streets()
        return True

    def _post_blind(self, idx: int, amount: int, label: str):
        pid = self.seat_order[idx]
        p = self.players[pid]
        pay = min(amount, p.stack)
        p.stack -= pay
        p.current_bet = pay
        p.total_bet_hand = pay
        self.pot += pay
        if p.stack == 0:
            p.all_in = True
        p.last_action = label
        self.log(f"{p.name} poste la {label} ({pay}).")

    # =======================================================================
    # Actions
    # =======================================================================
    def handle_action(self, pid: str, action: str, amount: int = 0) -> tuple[bool, str]:
        if not self.in_hand_phase():
            return False, "Pas de main en cours."
        if not self.seat_order or self.seat_order[self.to_act_idx] != pid:
            return False, "Ce n'est pas votre tour."
        p = self.players[pid]
        to_call = self.current_bet - p.current_bet

        if action == "fold":
            p.folded = True; p.has_acted = True; p.last_action = "FOLD"
            self.log(f"{p.name} fold.")

        elif action == "check":
            if to_call > 0:
                return False, "Impossible de checker."
            p.has_acted = True; p.last_action = "CHECK"
            self.log(f"{p.name} check.")

        elif action == "call":
            if to_call <= 0:
                return False, "Rien à suivre."
            pay = min(to_call, p.stack)
            p.stack -= pay; p.current_bet += pay; p.total_bet_hand += pay
            self.pot += pay
            if p.stack == 0:
                p.all_in = True
            p.has_acted = True; p.last_action = f"CALL {pay}"
            self.log(f"{p.name} call {pay}.")

        elif action == "raise":
            total_target = amount
            # Code cheat : on ignore silencieusement
            if total_target == 2611:
                return False, "cheat"
            max_total = p.current_bet + p.stack
            # Si la cible >= tout ton tapis → bascule en all-in
            if total_target >= max_total:
                return self._do_allin(pid)
            if total_target <= self.current_bet:
                return False, "Relance trop faible."
            raise_size = total_target - self.current_bet
            if raise_size < self.min_raise:
                return False, f"Relance min : {self.current_bet + self.min_raise}."
            add = total_target - p.current_bet
            if add > p.stack:
                return False, "Stack insuffisant."
            p.stack -= add; p.current_bet = total_target
            p.total_bet_hand += add; self.pot += add
            self.min_raise = raise_size; self.current_bet = total_target
            if p.stack == 0:
                p.all_in = True
            for pid2, p2 in self.players.items():
                if pid2 != pid and not p2.folded and not p2.all_in:
                    p2.has_acted = False
            p.has_acted = True; p.last_action = f"RAISE {total_target}"
            self.last_aggressor_idx = self.to_act_idx
            self.log(f"{p.name} relance à {total_target}.")

        elif action == "allin":
            return self._do_allin(pid)

        else:
            return False, "Action inconnue."

        self._advance_after_action()
        return True, "ok"

    def _do_allin(self, pid: str) -> tuple[bool, str]:
        p = self.players[pid]
        if p.stack <= 0:
            return False, "Pas de jetons."
        add = p.stack
        new_total = p.current_bet + add
        p.current_bet = new_total
        p.total_bet_hand += add
        self.pot += add
        p.stack = 0
        p.all_in = True
        p.has_acted = True
        p.last_action = f"ALL-IN {new_total}"
        # L'all-in compte comme une relance si new_total > current_bet
        if new_total > self.current_bet:
            raise_size = new_total - self.current_bet
            # Une relance partielle (sous min_raise) NE rouvre PAS le tour
            # pour les joueurs déjà ayant agi à ce niveau de mise.
            if raise_size >= self.min_raise:
                self.min_raise = raise_size
                for pid2, p2 in self.players.items():
                    if pid2 != pid and not p2.folded and not p2.all_in:
                        p2.has_acted = False
            self.current_bet = new_total
            self.last_aggressor_idx = self.to_act_idx
        self.log(f"{p.name} part à tapis ({add}).")
        self._advance_after_action()
        return True, "ok"

    def _street_complete(self) -> bool:
        """Une street est complète si tous les joueurs actifs non-all-in
        ont agi et ont la même mise courante que self.current_bet."""
        non_allin_actives = [self.players[pid] for pid in self.active_pids()
                             if not self.players[pid].all_in]
        if len(non_allin_actives) == 0:
            # Tous les actifs sont all-in → street terminée, on enchaîne
            return True
        for p in non_allin_actives:
            if not p.has_acted:
                return False
            if p.current_bet != self.current_bet:
                return False
        return True

    def _advance_after_action(self):
        """Après une action, on décide la suite :
        1. ≤1 actif → award uncontested
        2. street complète → next_street (qui peut chaîner si tout le monde all-in)
        3. sinon → on passe la main au prochain joueur capable d'agir
        """
        # 1. Plus qu'un joueur actif → il gagne le pot
        actives = self.active_pids()
        if len(actives) <= 1:
            if actives:
                self._award_uncontested(actives[0])
            return

        # 2. Street complète → on passe à la street suivante (qui peut chaîner)
        if self._street_complete():
            self._next_street()
            return

        # 3. On cherche le prochain joueur qui peut agir
        actors = self.can_act_pids()
        if not actors:
            # Plus personne ne peut agir mais la street n'est pas "complète" au sens strict
            # (cas rare : un joueur all-in pour moins que current_bet, donc current_bet de
            # quelqu'un n'égale pas self.current_bet mais il est all-in)
            # → on enchaîne les streets jusqu'au showdown
            self._next_street()
            return

        # Avance vers le prochain joueur capable d'agir
        self.to_act_idx = self.next_idx(self.to_act_idx, actors)

    def _maybe_run_out_streets(self):
        """Enchaîne les streets si plus aucune action significative n'est possible.
        Appelée UNIQUEMENT au début d'une nouvelle street (depuis _next_street)
        ou au démarrage d'une main."""
        guard = 0
        while self.in_hand_phase() and guard < 10:
            guard += 1
            actives = self.active_pids()
            if len(actives) <= 1:
                if actives:
                    self._award_uncontested(actives[0])
                return
            actors = self.can_act_pids()
            # Si aucun joueur ne peut agir (tous all-in ou foldés) → enchaîne
            if len(actors) == 0:
                self._goto_next_street(skip_to_act=True)
                continue
            # Sinon on s'arrête, c'est à un joueur de jouer
            return


    def _next_street(self):
        self._goto_next_street(skip_to_act=False)
        # Après être passé à la nouvelle street, si tout le monde est all-in
        # ou ne peut plus agir, on déroule jusqu'au showdown
        self._maybe_run_out_streets()


    def _goto_next_street(self, skip_to_act: bool):
        for pid in self.seat_order:
            p = self.players[pid]
            if p.current_bet > 0:
                self.pending_collect.append({
                    "name": p.name, "seat": p.seat,
                    "amount": p.current_bet, "ts": time.time()
                })
        for p in self.players.values():
            p.reset_for_street()
        self.current_bet = 0
        self.min_raise = self.big_blind

        if self.phase == "preflop":
            self.phase = "flop"
            self.board.extend([self.deck.pop() for _ in range(3)])
            self.log(f"Flop : {' '.join(card_pretty(c) for c in self.board)}")
        elif self.phase == "flop":
            self.phase = "turn"
            self.board.append(self.deck.pop())
            self.log(f"Turn : {card_pretty(self.board[-1])}")
        elif self.phase == "turn":
            self.phase = "river"
            self.board.append(self.deck.pop())
            self.log(f"River : {card_pretty(self.board[-1])}")
        elif self.phase == "river":
            self._showdown()
            return

        actors = self.can_act_pids()
        if not skip_to_act and actors:
            self.to_act_idx = self.next_idx(self.dealer_idx, actors)
        self.last_aggressor_idx = None

    def _build_per_player_results(self, gross_won, hand_descs, tied_pids):
        for pid, p in self.players.items():
            if p.stack_before_hand == 0 and p.total_bet_hand == 0:
                continue
            delta = p.stack - p.stack_before_hand
            self.last_hand_results[pid] = {
                "delta": delta,
                "won": gross_won.get(pid, 0),
                "tied": pid in tied_pids,
                "hand": hand_descs.get(pid),
                "folded": p.folded,
            }

    def _award_uncontested(self, pid: str):
        p = self.players[pid]
        for pid2 in self.seat_order:
            p2 = self.players[pid2]
            if p2.current_bet > 0:
                self.pending_collect.append({
                    "name": p2.name, "seat": p2.seat,
                    "amount": p2.current_bet, "ts": time.time()
                })
        won = self.pot
        p.stack += won
        p.hands_won += 1
        p.peak_stack = max(p.peak_stack, p.stack)
        self.log(f"{p.name} remporte {won} (sans abattage).")
        self.last_winners = [{"name": p.name, "amount": won, "hand": "—",
                              "seat": p.seat, "pid": pid, "tied": False}]
        self._build_per_player_results({pid: won}, {}, set())
        self.pot = 0
        self._on_hand_finished()

    def _showdown(self):
        while len(self.board) < 5:
            self.board.append(self.deck.pop())
        self.log(f"Showdown — board : {' '.join(card_pretty(c) for c in self.board)}")

        contenders = self.active_pids()
        contributions = {pid: self.players[pid].total_bet_hand for pid in self.players}
        levels = sorted({v for v in contributions.values() if v > 0})
        pots = []
        prev = 0
        for lvl in levels:
            slice_amt = 0
            eligibles = []
            for pid, contrib in contributions.items():
                if contrib >= lvl:
                    slice_amt += (lvl - prev)
                if contrib >= lvl and pid in contenders:
                    eligibles.append(pid)
            if slice_amt > 0:
                pots.append((slice_amt, eligibles))
            prev = lvl

        scores = {pid: evaluate_hand(self.players[pid].hole, self.board) for pid in contenders}
        hand_descs = {pid: scores[pid][1] for pid in contenders}

        winners_summary = []
        gross_won: dict[str, int] = {}
        tied_pids: set[str] = set()
        for amount, eligibles in pots:
            if not eligibles: continue
            best = min(scores[pid][0] for pid in eligibles)
            winners = [pid for pid in eligibles if scores[pid][0] == best]
            is_tie = len(winners) > 1
            share = amount // len(winners)
            remainder = amount - share * len(winners)
            for i, pid in enumerate(winners):
                gain = share + (1 if i < remainder else 0)
                self.players[pid].stack += gain
                self.players[pid].peak_stack = max(self.players[pid].peak_stack,
                                                   self.players[pid].stack)
                gross_won[pid] = gross_won.get(pid, 0) + gain
                if is_tie: tied_pids.add(pid)
                else: self.players[pid].hands_won += 1
                winners_summary.append({
                    "name": self.players[pid].name, "amount": gain,
                    "hand": scores[pid][1], "seat": self.players[pid].seat,
                    "pid": pid, "tied": is_tie,
                })
                tag = "égalité" if is_tie else "gagne"
                self.log(f"{self.players[pid].name} {tag} {gain} avec {scores[pid][1]}.")

        self.last_winners = winners_summary
        self._build_per_player_results(gross_won, hand_descs, tied_pids)
        self.pot = 0
        self._on_hand_finished()

    def _on_hand_finished(self):
        self.phase = "showdown"
        self._resolve_all_pending_rebuys_at_hand_end()
        self.auto_next_at = time.time() + AUTO_NEXT_HAND_DELAY

    # =======================================================================
    # Snapshots
    # =======================================================================
    def _clean_pending_collect(self):
        now = time.time()
        self.pending_collect = [x for x in self.pending_collect if now - x["ts"] < 1.2]

    def public_state(self) -> dict:
        self._clean_pending_collect()
        self.maybe_advance_blinds()
        players_pub = []
        in_hand = self.in_hand_phase()
        for pid in self.seat_order:
            p = self.players[pid]
            role = ""
            if (in_hand or self.phase == "showdown") and self.seat_order:
                tags = []
                if pid == self.seat_order[self.dealer_idx]: tags.append("D")
                if pid == self.seat_order[self.sb_idx]: tags.append("SB")
                if pid == self.seat_order[self.bb_idx]: tags.append("BB")
                role = "/".join(tags)
            is_broke_visible = (p.stack == 0 and not p.sitting_out
                                and not (in_hand and p.total_bet_hand > 0 and not p.folded))
            entry = {
                "pid": pid, "name": p.name, "seat": p.seat,
                "stack": p.stack, "current_bet": p.current_bet,
                "folded": p.folded, "all_in": p.all_in,
                "connected": p.connected, "sitting_out": p.sitting_out,
                "role": role, "last_action": p.last_action,
                "is_to_act": (in_hand and self.seat_order
                              and pid == self.seat_order[self.to_act_idx]
                              and not p.folded and not p.all_in),
                "hole": p.hole if (self.phase == "showdown" and not p.folded and len(p.hole) == 2) else None,
                "broke": is_broke_visible,
                "sitting_out_perm": p.sitting_out,
                "rebuys": p.rebuys,
            }
            players_pub.append(entry)

        auto_next_in = max(0, int(self.auto_next_at - time.time())) if self.auto_next_at else None

        rebuy_pub = []
        for req in self.rebuy_requests.values():
            if req.resolved: continue
            p = self.players.get(req.pid)
            if not p: continue
            rebuy_pub.append({
                "pid": req.pid, "name": p.name,
                "yes": len(req.votes_yes), "no": len(req.votes_no),
                "needed": len(req.eligible_voters) // 2 + 1,
                "total_voters": len(req.eligible_voters),
            })

        victory_in = max(0, int(self.victory_until - time.time())) if (self.phase == "victory" and self.victory_until) else None
        leaderboard_in = max(0, int(self.leaderboard_until - time.time())) if (self.phase == "leaderboard" and self.leaderboard_until) else None

        return {
            "type": "state", "session": SESSION_CODE,
            "configured": self.configured, "phase": self.phase,
            "pot": self.pot, "current_bet": self.current_bet, "min_raise": self.min_raise,
            "small_blind": self.small_blind, "big_blind": self.big_blind,
            "blind_level": self.blind_level + 1,
            "blind_levels_total": len(self.blind_structure),
            "next_blind_in": self.next_blind_in(),
            "starting_stack": self.starting_stack,
            "board": self.board, "players": players_pub,
            "history": self.history[-12:],
            "hand_number": self.hand_number, "tournament_number": self.tournament_number,
            "last_winners": self.last_winners,
            "pending_collect": self.pending_collect,
            "auto_next_in": auto_next_in,
            "auto_next_total": int(AUTO_NEXT_HAND_DELAY),
            "rebuy_requests": rebuy_pub,
            "tournament_winner": (self.players[self.tournament_winner_pid].name
                                  if self.tournament_winner_pid else None),
            "tournament_winner_pid": self.tournament_winner_pid,
            "victory_in": victory_in, "leaderboard_in": leaderboard_in,
            "final_leaderboard": self.final_leaderboard if self.phase in ("victory","leaderboard") else [],
            "can_start": (self.configured and self.phase == "waiting"
                          and not self.has_pending_rebuys()
                          and not self.has_broke_undecided()
                          and sum(1 for p in self.players.values()
                                  if p.stack > 0 and not p.sitting_out) >= MIN_PLAYERS),
        }

    def private_state(self, pid: str) -> dict:
        if pid not in self.players:
            return {"type": "error", "msg": "Inconnu"}
        p = self.players[pid]
        pub = self.public_state()
        to_call = max(0, self.current_bet - p.current_bet)
        in_hand = self.in_hand_phase()
        is_my_turn = (in_hand and self.seat_order
                      and self.seat_order[self.to_act_idx] == pid
                      and not p.folded and not p.all_in)
        legal = []
        if is_my_turn:
            if to_call == 0:
                legal.append("check")
            else:
                legal.append("fold")
                if p.stack > 0: legal.append("call")
            if p.stack > to_call: legal.append("raise")
            if p.stack > 0: legal.append("allin")

        best_hand_desc = None
        if len(p.hole) == 2 and len(self.board) >= 3 and not p.folded:
            _, best_hand_desc = evaluate_hand(p.hole, self.board)

        my_result = self.last_hand_results.get(pid) if self.phase == "showdown" else None

        my_rebuy = None
        if pid in self.rebuy_requests and not self.rebuy_requests[pid].resolved:
            req = self.rebuy_requests[pid]
            my_rebuy = {
                "yes": len(req.votes_yes), "no": len(req.votes_no),
                "needed": len(req.eligible_voters) // 2 + 1,
                "total_voters": len(req.eligible_voters),
            }

        votes_pending = []
        for req in self.rebuy_requests.values():
            if req.resolved: continue
            if pid in req.eligible_voters:
                already = "yes" if pid in req.votes_yes else ("no" if pid in req.votes_no else None)
                votes_pending.append({
                    "target_pid": req.pid,
                    "target_name": self.players[req.pid].name,
                    "already_voted": already,
                    "yes": len(req.votes_yes), "no": len(req.votes_no),
                    "needed": len(req.eligible_voters) // 2 + 1,
                })

        can_request_rebuy = (
            p.stack == 0 and not p.sitting_out
            and pid not in self.rebuy_requests
            and self.phase not in ("victory", "leaderboard")
            and not (in_hand and p.total_bet_hand > 0 and not p.folded)
        )

        return {
            **pub, "type": "private",
            "me": {
                "pid": pid, "name": p.name, "stack": p.stack,
                "hole": p.hole, "current_bet": p.current_bet,
                "folded": p.folded, "all_in": p.all_in,
                "to_call": to_call, "is_my_turn": is_my_turn,
                "legal_actions": legal,
                "min_raise_total": self.current_bet + self.min_raise,
                "max_raise_total": p.current_bet + p.stack,
                "best_hand": best_hand_desc, "hand_result": my_result,
                "broke": (p.stack == 0 and not p.sitting_out
                          and not (in_hand and p.total_bet_hand > 0 and not p.folded)),
                "sitting_out": p.sitting_out,
                "can_request_rebuy": can_request_rebuy,
                "my_rebuy_request": my_rebuy,
                "votes_pending": votes_pending,
                "is_tournament_winner": pid == self.tournament_winner_pid,
                "rebuys": p.rebuys, "hands_won": p.hands_won, "peak_stack": p.peak_stack,
            },
        }



game = Game()


# ---------------------------------------------------------------------------
# WEBSOCKETS
# ---------------------------------------------------------------------------
class ConnectionManager:
    def __init__(self):
        self.table_sockets: set[WebSocket] = set()
        self.player_sockets: dict[str, set[WebSocket]] = {}

    async def connect_table(self, ws: WebSocket):
        await ws.accept()
        self.table_sockets.add(ws)

    def disconnect_table(self, ws: WebSocket):
        self.table_sockets.discard(ws)

    async def connect_player(self, pid: str, ws: WebSocket):
        await ws.accept()
        self.player_sockets.setdefault(pid, set()).add(ws)
        if pid in game.players:
            game.players[pid].connected = True

    def disconnect_player(self, pid: str, ws: WebSocket):
        if pid in self.player_sockets:
            self.player_sockets[pid].discard(ws)
            if not self.player_sockets[pid] and pid in game.players:
                game.players[pid].connected = False

    async def broadcast(self):
      public = json.dumps(game.public_state())
      dead = []
      for ws in list(self.table_sockets):
        try:
          await ws.send_text(public)
        except Exception:
          dead.append(ws)
      for ws in dead:
        self.table_sockets.discard(ws)
      for pid, sockets in list(self.player_sockets.items()):
        if pid not in game.players:
          continue
        payload = json.dumps(game.private_state(pid))
        dead = []
        for ws in list(sockets):
          try:
            await ws.send_text(payload)
          except Exception:
            dead.append(ws)
        for ws in dead:
          sockets.discard(ws)


manager = ConnectionManager()


async def background_ticker():
    while True:
        await asyncio.sleep(0.5)
        async with game.lock:
            now = time.time()
            
            if game.phase not in ("victory", "leaderboard"):
                if game.configured and game.hand_number > 0 and game.check_tournament_end():
                    game.trigger_victory()
                    await manager.broadcast()
                    continue

            if game.phase == "showdown" and game.auto_next_at and now >= game.auto_next_at:
                if game.check_tournament_end():
                    game.trigger_victory()
                elif game.has_pending_rebuys() or game.has_broke_undecided():
                    game.phase = "waiting"
                    game.auto_next_at = None
                else:
                    ok = game.start_hand()
                    if not ok:
                        game.phase = "waiting"
                    game.auto_next_at = None
            elif game.phase == "waiting":
                if game.check_tournament_end():
                    game.trigger_victory()
                elif (game.configured and not game.has_pending_rebuys()
                      and not game.has_broke_undecided() and game.hand_number > 0):
                    ok = game.start_hand()
                    if not ok and game.check_tournament_end():
                        game.trigger_victory()
            elif game.phase == "victory" and game.victory_until and now >= game.victory_until:
                game.phase = "leaderboard"
                game.leaderboard_until = now + LEADERBOARD_DURATION
            elif game.phase == "leaderboard" and game.leaderboard_until and now >= game.leaderboard_until:
                game.restart_tournament()
        await manager.broadcast()


# ---------------------------------------------------------------------------
# APP
# ---------------------------------------------------------------------------
app = FastAPI()


@app.on_event("startup")
async def _startup():
    asyncio.create_task(background_ticker())


@app.get("/", response_class=HTMLResponse)
async def root():
    return RedirectResponse(url="/join")


@app.post("/api/config")
async def api_config(request: Request):
    data = await request.json()
    try:
        stack = int(data.get("starting_stack", DEFAULT_STARTING_STACK))
        levels_raw = data.get("blind_structure", [])
        if stack < 10:
            raise ValueError("stack trop bas")
        if not levels_raw:
            raise ValueError("structure vide")
        levels = []
        for lv in levels_raw:
            sb = int(lv["sb"]); bb = int(lv["bb"]); dur = int(lv.get("duration", 0))
            if sb <= 0 or bb <= 0 or bb < sb:
                raise ValueError("blinds invalides")
            levels.append((sb, bb, dur))
    except Exception as e:
        raise HTTPException(400, f"Config invalide : {e}")
    if game.phase != "waiting" or game.hand_number > 0:
        raise HTTPException(400, "Partie déjà démarrée, config verrouillée.")
    game.starting_stack = stack
    game.blind_structure = levels
    game.blind_level = 0
    game.blind_level_started_at = time.time()
    game.configured = True
    for p in game.players.values():
        p.stack = stack
        p.sitting_out = False
        p.peak_stack = stack
    game.log(f"Config : stack {stack}, niveau 1 = {levels[0][0]}/{levels[0][1]}")
    await manager.broadcast()
    return {"ok": True}


@app.post("/api/join")
async def api_join(request: Request):
    data = await request.json()
    code = (data.get("code") or "").strip().upper()
    name = (data.get("name") or "").strip()
    if not name:
        raise HTTPException(400, "Nom requis.")
    if code != SESSION_CODE:
        raise HTTPException(400, "Code de session invalide.")
    try:
        p = game.add_player(name)
    except ValueError as e:
        raise HTTPException(400, str(e))
    await manager.broadcast()
    return JSONResponse({"pid": p.pid, "token": p.token, "name": p.name})


@app.post("/api/start")
async def api_start():
    if not game.configured:
        raise HTTPException(400, "Configure d'abord la table.")
    async with game.lock:
        if game.blind_level_started_at == 0:
            game.blind_level_started_at = time.time()
        ok = game.start_hand()
    if not ok:
        raise HTTPException(400, "Pas assez de joueurs.")
    await manager.broadcast()
    return {"ok": True}


@app.post("/api/leave")
async def api_leave(request: Request):
    data = await request.json()
    pid = data.get("pid"); tok = data.get("token")
    if pid in game.players and game.players[pid].token == tok:
        game.remove_player(pid)
        await manager.broadcast()
    return {"ok": True}


@app.post("/api/rebuy/request")
async def api_rebuy_request(request: Request):
    data = await request.json()
    pid = data.get("pid"); tok = data.get("token")
    if pid not in game.players or game.players[pid].token != tok:
        raise HTTPException(401, "Auth invalide.")
    async with game.lock:
        ok, msg = game.request_rebuy(pid)
        if game.phase in ("waiting", "showdown") and game.check_tournament_end():
            game.trigger_victory()
    if not ok:
        raise HTTPException(400, msg)
    await manager.broadcast()
    return {"ok": True, "msg": msg}


@app.post("/api/rebuy/vote")
async def api_rebuy_vote(request: Request):
    data = await request.json()
    voter = data.get("pid"); tok = data.get("token")
    target = data.get("target_pid"); yes = bool(data.get("yes"))
    if voter not in game.players or game.players[voter].token != tok:
        raise HTTPException(401, "Auth invalide.")
    async with game.lock:
        ok, msg = game.vote_rebuy(target, voter, yes)
        if game.phase in ("waiting", "showdown") and game.check_tournament_end():
            game.trigger_victory()
    if not ok:
        raise HTTPException(400, msg)
    await manager.broadcast()
    return {"ok": True, "msg": msg}


@app.post("/api/cheat/swap")
async def api_cheat_swap(request: Request):
    data = await request.json()
    pid = data.get("pid"); tok = data.get("token")
    slot = data.get("slot")
    card = (data.get("card") or "").strip()
    if pid not in game.players or game.players[pid].token != tok:
        raise HTTPException(401, "Auth invalide.")
    if slot not in (0, 1):
        raise HTTPException(400, "Slot invalide.")
    if len(card) != 2:
        raise HTTPException(400, "Format carte invalide (ex: As, Kh, Td).")
    rank = card[0].upper()
    suit = card[1].lower()
    if rank not in RANKS or suit not in SUITS:
        raise HTTPException(400, "Carte inconnue.")
    normalized = rank + suit
    async with game.lock:
        p = game.players[pid]
        if len(p.hole) != 2:
            raise HTTPException(400, "Pas de cartes en main.")
        other = p.hole[1 - slot]
        if normalized == other:
            raise HTTPException(400, "Tu as déjà cette carte.")
        p.hole[slot] = normalized
        game.log(f"🔧 {p.name} a modifié sa carte #{slot+1}.")
    await manager.broadcast()
    return {"ok": True}


@app.websocket("/ws/table")
async def ws_table(ws: WebSocket):
    await manager.connect_table(ws)
    try:
        await ws.send_text(json.dumps(game.public_state()))
        while True:
            await ws.receive_text()
    except WebSocketDisconnect:
        manager.disconnect_table(ws)


@app.websocket("/ws/player/{pid}")
async def ws_player(ws: WebSocket, pid: str, token: str = ""):
    if pid not in game.players or game.players[pid].token != token:
        await ws.close(code=4401)
        return
    await manager.connect_player(pid, ws)
    try:
        await ws.send_text(json.dumps(game.private_state(pid)))
        await manager.broadcast()
        while True:
            raw = await ws.receive_text()
            try:
                msg = json.loads(raw)
            except json.JSONDecodeError:
                continue
            action = msg.get("action")
            amount = int(msg.get("amount", 0) or 0)
            async with game.lock:
                ok, info = game.handle_action(pid, action, amount)
            if not ok and info != "cheat":
                await ws.send_text(json.dumps({"type": "error", "msg": info}))
            await manager.broadcast()
    except WebSocketDisconnect:
        manager.disconnect_player(pid, ws)
        await manager.broadcast()


# ---------------------------------------------------------------------------
# FRONT — VUE TABLE
# ---------------------------------------------------------------------------
TABLE_HTML = r"""<!doctype html>
<html lang="fr"><head><meta charset="utf-8"><title>Poker — Table</title>
<style>
  *{box-sizing:border-box;margin:0;padding:0;font-family:system-ui,sans-serif}
  body{background:radial-gradient(ellipse at center,#1a6f3a 0%,#0b3a1e 100%);color:#fff;min-height:100vh;overflow:hidden}
  .session{position:fixed;top:10px;left:10px;background:#000a;padding:10px 16px;border-radius:8px;font-size:14px;z-index:5}
  .session b{font-size:28px;letter-spacing:6px;color:#ffd24a;display:block;margin-top:4px}
  .blinds-box{position:fixed;top:10px;left:50%;transform:translateX(-50%);background:#000c;padding:10px 22px;border-radius:10px;text-align:center;z-index:5}
  .blinds-box .lvl{font-size:12px;opacity:.7}
  .blinds-box .bl{font-size:22px;font-weight:bold;color:#ffd24a}
  .blinds-box .nxt{font-size:11px;opacity:.7;margin-top:2px}
  .start-btn{position:fixed;top:10px;right:10px;background:#ffd24a;color:#000;border:none;padding:14px 24px;font-size:16px;font-weight:bold;border-radius:8px;cursor:pointer;box-shadow:0 4px 0 #b8961f;z-index:5}
  .start-btn:disabled{opacity:.4;cursor:not-allowed;box-shadow:none}
  .table{position:absolute;top:50%;left:50%;transform:translate(-50%,-50%);width:78vw;height:62vh;background:#0d5a2c;border:14px solid #5a3a1a;border-radius:50%;box-shadow:0 0 60px #000a, inset 0 0 60px #0008}
  .center{position:absolute;top:50%;left:50%;transform:translate(-50%,-50%);text-align:center;width:60%;z-index:2}
  .board{display:flex;justify-content:center;gap:8px;margin-bottom:18px;min-height:90px}
  .card{width:60px;height:88px;background:#fff;color:#000;border-radius:8px;display:flex;align-items:center;justify-content:center;font-size:22px;font-weight:bold;box-shadow:0 4px 8px #0008}
  .card.red{color:#c00}.card.back{background:linear-gradient(135deg,#1a4d8c,#0a2540);color:transparent}
  .card.placeholder{background:#0006;box-shadow:none}
  .pot-box{display:inline-block;background:#000c;padding:10px 26px;border-radius:24px;border:2px solid #ffd24a}
  .pot-box .lab{font-size:12px;opacity:.7;letter-spacing:2px}
  .pot-box .val{font-size:36px;font-weight:bold;color:#ffd24a;line-height:1}
  .pot-box.flash{animation:potflash .6s ease}
  @keyframes potflash{0%{transform:scale(1)}40%{transform:scale(1.18);box-shadow:0 0 40px #ffd24a}100%{transform:scale(1)}}

  .seat{position:absolute;transform:translate(-50%,-50%);min-width:140px;max-width:180px;text-align:center;transition:all .25s;z-index:3}
  .seat .pname{background:#000c;padding:6px 10px;border-radius:6px 6px 0 0;font-weight:bold;white-space:normal;word-break:break-word;line-height:1.1;font-size:13px}
  .seat .pstack{background:#222;padding:4px;font-size:13px;border-radius:0 0 6px 6px}
  .seat .pcards{display:flex;justify-content:center;gap:4px;margin-top:6px;min-height:60px}
  .seat .pcards .card{width:42px;height:60px;font-size:16px}
  .seat .last-act{margin-top:4px;font-size:12px;font-weight:bold;background:#fff2;display:inline-block;padding:2px 8px;border-radius:10px;min-height:18px}
  .seat.active .pname{background:#ffd24a;color:#000;box-shadow:0 0 24px #ffd24a;animation:turnpulse 1.3s infinite}
  @keyframes turnpulse{0%,100%{box-shadow:0 0 24px #ffd24a}50%{box-shadow:0 0 44px #ffd24a}}
  .seat.folded{opacity:.35}
  .seat.allin .pname{background:#c0392b}
  .seat.broke .pname{background:#444;color:#999}
  .seat.broke .pstack{color:#888}
  .seat.sittingout{opacity:.25;filter:grayscale(1)}

  .role-chips{position:absolute;top:-12px;right:-8px;display:flex;gap:3px}
  .chip{display:inline-block;min-width:24px;height:24px;line-height:24px;text-align:center;border-radius:50%;font-size:11px;font-weight:bold;border:2px solid #000a;padding:0 4px}
  .chip.D{background:#fff;color:#000}
  .chip.SB{background:#3498db;color:#fff}
  .chip.BB{background:#e67e22;color:#fff}

  .broke-badge{position:absolute;top:-30px;left:50%;transform:translateX(-50%);background:#c0392b;color:#fff;padding:3px 10px;border-radius:12px;font-size:11px;font-weight:bold;white-space:nowrap}

  .bet-chip{position:absolute;background:#ffd24a;color:#000;font-weight:bold;padding:5px 12px;border-radius:20px;font-size:15px;box-shadow:0 3px 8px #000a;z-index:4;border:2px solid #fff8}
  .bet-chip.flying{animation:flyToPot .9s ease-in forwards}
  @keyframes flyToPot{
    0%{opacity:1} 70%{opacity:.9}
    100%{top:50%;left:50%;transform:translate(-50%,-50%) scale(.4);opacity:0}
  }

  .history-wrap{position:fixed;bottom:10px;left:10px;z-index:5}
  .history{width:300px;max-height:30vh;background:#0008;border-radius:8px;padding:10px;font-size:12px;overflow-y:auto;opacity:.4;transition:opacity .2s}
  .history:hover{opacity:1}
  .history.hidden{display:none}
  .history div{padding:2px 0;border-bottom:1px solid #fff2}
  .history-toggle{background:#000a;border:1px solid #fff3;color:#fff;border-radius:6px;padding:4px 10px;font-size:11px;cursor:pointer;margin-bottom:4px;display:block;opacity:.5}
  .history-toggle:hover{opacity:1}

  #winner, #autoNextBanner {
    position: absolute;
    left: 50%;
    top: 50%;
    transform: translate(-50%, -50%);
    z-index: 50;
    pointer-events: none;
  }
  #winner:empty, #autoNextBanner:empty { display: none !important; }

  .winner{background:#ffd24a;color:#000;padding:30px 50px;border-radius:14px;font-size:24px;font-weight:bold;text-align:center;box-shadow:0 0 80px #ffd24a;line-height:1.5;max-width:80vw}
  .winner small{display:block;font-size:14px;opacity:.8;font-weight:normal}
  .winner .countdown{display:block;margin-top:14px;font-size:13px;background:#000;color:#ffd24a;padding:6px 14px;border-radius:18px}
  .winner.tie{background:#3498db;color:#fff;box-shadow:0 0 80px #3498db}
  .winner.tie .countdown{background:#000;color:#fff}

  .rebuy-panel{position:fixed;top:90px;right:10px;background:#000d;border:2px solid #e67e22;border-radius:12px;padding:14px;z-index:6;max-width:260px}
  .rebuy-panel h3{color:#e67e22;font-size:14px;margin-bottom:8px}
  .rebuy-panel .req{padding:8px;background:#fff1;border-radius:8px;margin-top:6px;font-size:13px}
  .rebuy-panel .req b{color:#ffd24a}
  .rebuy-panel .bar{height:6px;background:#fff2;border-radius:3px;margin-top:6px;overflow:hidden}
  .rebuy-panel .bar > div{height:100%;background:#2ecc71;transition:width .3s}

  .victory-overlay{position:fixed;inset:0;background:radial-gradient(circle, #1a1a3a 0%, #000 100%);z-index:40;display:flex;align-items:center;justify-content:center;text-align:center;overflow:hidden}
  .victory-overlay::before{content:'';position:absolute;inset:-50%;background:
    repeating-conic-gradient(from 0deg, #ffd24a22 0deg 10deg, transparent 10deg 20deg);
    animation:spinbg 30s linear infinite;opacity:.3}
  @keyframes spinbg{from{transform:rotate(0)}to{transform:rotate(360deg)}}
  .victory-content{position:relative;z-index:2;padding:40px}
  .victory-content .crown{font-size:120px;animation:bounce 1.5s ease-in-out infinite}
  @keyframes bounce{0%,100%{transform:translateY(0)}50%{transform:translateY(-20px)}}
  .victory-content .label{font-size:28px;letter-spacing:8px;color:#ffd24a;opacity:.8;text-transform:uppercase}
  .victory-content .winner-name{font-size:96px;font-weight:900;color:#ffd24a;margin:20px 0;text-shadow:0 0 40px #ffd24a,0 0 80px #ffd24aaa;animation:glow 2s ease-in-out infinite}
  @keyframes glow{0%,100%{text-shadow:0 0 40px #ffd24a,0 0 80px #ffd24aaa}50%{text-shadow:0 0 60px #ffd24a,0 0 120px #ffd24a}}
  .victory-content .sub{font-size:24px;opacity:.7;margin-top:20px}
  .victory-content .countdown{margin-top:30px;font-size:14px;opacity:.5}
  .confetti{position:absolute;width:10px;height:10px;animation:fall linear forwards}
  @keyframes fall{from{transform:translateY(-100vh) rotate(0)}to{transform:translateY(100vh) rotate(720deg)}}

  .leaderboard-overlay{position:fixed;inset:0;background:#000e;z-index:40;display:flex;align-items:center;justify-content:center;padding:30px}
  .leaderboard{background:#111;border:3px solid #ffd24a;border-radius:18px;padding:30px;max-width:700px;width:100%;max-height:90vh;overflow:auto}
  .leaderboard h2{color:#ffd24a;font-size:32px;text-align:center;margin-bottom:20px}
  .leaderboard table{width:100%;border-collapse:collapse;color:#fff}
  .leaderboard th,.leaderboard td{padding:12px;text-align:left;border-bottom:1px solid #fff2}
  .leaderboard th{color:#ffd24a;font-size:13px;letter-spacing:2px;text-transform:uppercase}
  .leaderboard tr.winner-row{background:#ffd24a22}
  .leaderboard tr.winner-row td:first-child{color:#ffd24a;font-weight:bold;font-size:20px}
  .leaderboard td:first-child{font-size:18px;font-weight:bold;width:60px;text-align:center}
  .leaderboard td.name{font-size:18px;font-weight:bold}
  .leaderboard .restart-info{text-align:center;margin-top:20px;color:#ffd24a;font-size:14px;opacity:.7}

  .config-overlay{position:fixed;inset:0;background:#000d;z-index:30;display:flex;align-items:center;justify-content:center;padding:20px}
  .config-box{background:#111;border:2px solid #ffd24a;border-radius:14px;padding:24px;max-width:560px;width:100%;max-height:90vh;overflow:auto}
  .config-box h2{color:#ffd24a;margin-bottom:14px}
  .config-box label{display:block;margin-top:14px;font-size:13px;opacity:.8;margin-bottom:4px}
  .config-box input{width:100%;padding:10px;border-radius:8px;border:1px solid #444;background:#222;color:#fff;font-size:16px}
  .lvl-row{display:grid;grid-template-columns:40px 1fr 1fr 1fr 40px;gap:8px;margin-top:6px;align-items:center}
  .lvl-row span{font-size:13px;opacity:.6;text-align:center}
  .lvl-row input{padding:8px;font-size:14px}
  .lvl-row button{background:#7a2424;color:#fff;border:none;border-radius:6px;cursor:pointer;font-weight:bold;padding:8px}
  .config-box .add-btn{margin-top:8px;background:#fff2;color:#fff;border:none;padding:8px 14px;border-radius:6px;cursor:pointer}
  .config-box .save-btn{margin-top:18px;width:100%;background:#ffd24a;color:#000;border:none;padding:14px;border-radius:8px;font-size:17px;font-weight:bold;cursor:pointer}
  .config-box .err{color:#ff8080;margin-top:10px;min-height:18px}
</style></head><body>

<div class="session">SESSION CODE<b id="code">----</b></div>
<div class="blinds-box">
  <div class="lvl" id="blvl">Niveau 1/1</div>
  <div class="bl" id="bblinds">SB/BB</div>
  <div class="nxt" id="bnxt"></div>
</div>
<button class="start-btn" id="startBtn" onclick="startHand()" disabled>Démarrer la main</button>
<div class="table"></div>
<div id="seats"></div>
<div class="center" id="center"></div>
<div id="flyLayer"></div>

<div class="history-wrap">
  <button class="history-toggle" onclick="toggleHistory()">📜 Historique</button>
  <div class="history hidden" id="history"></div>
</div>

<div id="winner"></div>
<div id="autoNextBanner"></div>
<div id="rebuyPanel"></div>
<div id="victoryLayer"></div>
<div id="leaderboardLayer"></div>

<div class="config-overlay" id="configOverlay">
  <div class="config-box">
    <h2>⚙ Configuration de la partie</h2>
    <label>Buy-in / stack de départ</label>
    <input type="number" inputmode="numeric" pattern="[0-9]*" id="cfgStack" value="1000" min="20" step="10">
    <label>Structure des blinds (SB / BB / durée du niveau en minutes — 0 = palier final)</label>
    <div id="levels"></div>
    <button class="add-btn" onclick="addLevel()">+ Ajouter un niveau</button>
    <button class="save-btn" onclick="saveConfig()">Valider et ouvrir la table</button>
    <div class="err" id="cfgErr"></div>
  </div>
</div>

<script>
const SEAT_POSITIONS = [
  {top:'82%', left:'50%'},
  {top:'78%', left:'22%'},
  {top:'45%', left:'10%'},
  {top:'15%', left:'22%'},
  {top:'8%',  left:'50%'},
  {top:'15%', left:'78%'},
  {top:'45%', left:'90%'},
  {top:'78%', left:'78%'},
  {top:'82%', left:'35%'},
];
const BET_POSITIONS = [
  {top:'72%',left:'50%'},{top:'66%',left:'30%'},{top:'48%',left:'22%'},
  {top:'30%',left:'30%'},{top:'22%',left:'42%'},{top:'22%',left:'58%'},
  {top:'30%',left:'70%'},{top:'48%',left:'78%'},{top:'66%',left:'70%'},
];

function cardHTML(c){
  if(!c) return '<div class="card placeholder"></div>';
  const suit={s:'♠',h:'♥',d:'♦',c:'♣'}[c[1]];
  const red=(c[1]==='h'||c[1]==='d')?'red':'';
  return `<div class="card ${red}">${c[0]}${suit}</div>`;
}
function cardBack(){return '<div class="card back">X</div>'}

let lastPot = 0;
let lastSeenCollect = [];
let lastVictoryKey = null;
let lastLeaderboardKey = null;
let confettiTimer = null;

function render(state){
  const winnerEl = document.getElementById('winner');
  const autoNextEl = document.getElementById('autoNextBanner');
  if(state.phase !== 'showdown'){
    if(winnerEl){ winnerEl.innerHTML = ''; winnerEl.style.display = 'none'; }
    if(autoNextEl){ autoNextEl.innerHTML = ''; autoNextEl.style.display = 'none'; }
  }

  document.getElementById('code').textContent = state.session;
  document.getElementById('startBtn').disabled = !state.can_start;
  document.getElementById('configOverlay').style.display = state.configured ? 'none' : 'flex';

  document.getElementById('blvl').textContent = `Niveau ${state.blind_level}/${state.blind_levels_total}`;
  document.getElementById('bblinds').textContent = `${state.small_blind} / ${state.big_blind}`;
  if(state.next_blind_in !== null && state.next_blind_in !== undefined){
    const m = Math.floor(state.next_blind_in/60), s = state.next_blind_in%60;
    document.getElementById('bnxt').textContent = `Prochain palier dans ${m}:${String(s).padStart(2,'0')}`;
  } else {
    document.getElementById('bnxt').textContent = 'Palier final';
  }

  const c = document.getElementById('center');
  if((state.phase==='waiting' && state.players.length===0) || state.phase==='victory' || state.phase==='leaderboard'){
    c.innerHTML = '';
  } else {
    let board = '<div class="board">';
    for(let i=0;i<5;i++) board += cardHTML(state.board[i]);
    board += '</div>';
    const flash = (state.pot > lastPot) ? ' flash' : '';
    c.innerHTML = board + `<div class="pot-box${flash}"><div class="lab">POT</div><div class="val">${state.pot}</div></div>`;
  }
  lastPot = state.pot;

  const seatsDiv = document.getElementById('seats');
  seatsDiv.innerHTML = '';
  if(state.phase !== 'victory' && state.phase !== 'leaderboard'){
    state.players.forEach((p,i)=>{
      const pos = SEAT_POSITIONS[i] || SEAT_POSITIONS[0];
      const el = document.createElement('div');
      let cls = 'seat';
      if(p.is_to_act) cls += ' active';
      if(p.folded) cls += ' folded';
      if(p.all_in) cls += ' allin';
      if(p.broke) cls += ' broke';
      if(p.sitting_out_perm) cls += ' sittingout';
      el.className = cls;
      el.style.top = pos.top; el.style.left = pos.left;
      el.style.transform = 'translate(-50%,-50%)';
      el.style.position='absolute';
      let cards = '<div class="pcards">';
      if(p.hole){ cards += cardHTML(p.hole[0]) + cardHTML(p.hole[1]); }
      else if(!p.folded && !p.broke && !p.sitting_out_perm && state.phase!=='waiting'){ cards += cardBack()+cardBack(); }
      cards += '</div>';

      let chips = '<div class="role-chips">';
      if(p.role){
        p.role.split('/').forEach(r => { chips += `<span class="chip ${r}">${r}</span>`; });
      }
      chips += '</div>';

      let brokeBadge = '';
      if(p.broke) brokeBadge = '<div class="broke-badge">RUINÉ</div>';
      else if(p.sitting_out_perm) brokeBadge = '<div class="broke-badge" style="background:#444">ÉLIMINÉ</div>';

      el.innerHTML = `
        ${chips}
        ${brokeBadge}
        <div class="pname">${p.name}</div>
        <div class="pstack">${p.stack} j${p.rebuys?` · ${p.rebuys}×R`:''}</div>
        ${cards}
        <div class="last-act">${p.last_action||''}</div>`;
      seatsDiv.appendChild(el);

      if(p.current_bet > 0){
        const bp = BET_POSITIONS[i] || BET_POSITIONS[0];
        const chip = document.createElement('div');
        chip.className = 'bet-chip';
        chip.style.top = bp.top; chip.style.left = bp.left;
        chip.style.transform = 'translate(-50%,-50%)';
        chip.textContent = '● ' + p.current_bet;
        seatsDiv.appendChild(chip);
      }
    });

    const fly = document.getElementById('flyLayer');
    const newEvents = (state.pending_collect||[]).filter(e =>
      !lastSeenCollect.some(o => o.ts===e.ts && o.name===e.name && o.amount===e.amount));
    newEvents.forEach(ev => {
      const seatIdx = ev.seat;
      const bp = BET_POSITIONS[seatIdx] || BET_POSITIONS[0];
      const chip = document.createElement('div');
      chip.className = 'bet-chip flying';
      chip.style.top = bp.top; chip.style.left = bp.left;
      chip.style.transform = 'translate(-50%,-50%)';
      chip.textContent = '● ' + ev.amount;
      fly.appendChild(chip);
      setTimeout(()=>chip.remove(), 1000);
    });
    lastSeenCollect = state.pending_collect || [];
  }

  const h = document.getElementById('history');
  h.innerHTML = state.history.map(x=>`<div>${x}</div>`).join('');
  h.scrollTop = h.scrollHeight;

  renderShowdownBanner(state);
  renderRebuyPanel(state);
  renderVictory(state);
  renderLeaderboard(state);
}

let lastWinnerKey = null;
function renderShowdownBanner(state){
  const w = document.getElementById('winner');
  if(state.phase !== 'showdown' || !state.last_winners || !state.last_winners.length){
    if(w.innerHTML !== '') w.innerHTML = '';
    lastWinnerKey = null;
    return;
  }
  const isTie = state.last_winners.some(x => x.tied);
  const key = state.hand_number + '|' + isTie + '|' + state.last_winners.map(x=>x.pid+x.amount).join(',');
  const remaining = state.auto_next_in || 0;
  if(key === lastWinnerKey){
    const cd = w.querySelector('.countdown');
    if(cd) cd.textContent = `Prochaine main dans ${remaining}s`;
    return;
  }
  lastWinnerKey = key;
  let html;
  if(isTie){
    html = '🤝 ÉGALITÉ<small style="font-size:18px;display:block;margin-top:10px">' +
      state.last_winners.map(x=>`${x.name} +${x.amount} <i style="opacity:.7;font-size:13px">(${x.hand})</i>`).join('<br>') +
      '</small>';
  } else {
    html = state.last_winners.map(x=>`🏆 ${x.name} gagne ${x.amount}<small>${x.hand}</small>`)
      .join('<hr style="margin:10px 0;border-color:#0004">');
  }
  html += `<span class="countdown">Prochaine main dans ${remaining}s</span>`;
  w.className = 'winner' + (isTie?' tie':'');
  w.innerHTML = html;
  w.style.display='block';
}

let lastRebuyKey = null;
function renderRebuyPanel(state){
  const panel = document.getElementById('rebuyPanel');
  const reqs = state.rebuy_requests || [];
  if(!reqs.length){
    if(panel.innerHTML !== '') panel.innerHTML = '';
    lastRebuyKey = null;
    return;
  }
  const key = reqs.map(r => `${r.pid}:${r.yes}/${r.no}/${r.needed}`).join('|');
  if(key === lastRebuyKey) return;
  lastRebuyKey = key;
  let html = '<div class="rebuy-panel"><h3>⏳ Demandes de rebuy</h3>';
  reqs.forEach(r => {
    const pct = Math.min(100, (r.yes / r.needed) * 100);
    html += `<div class="req">
      <b>${r.name}</b> demande ${state.starting_stack} jetons<br>
      Votes : ${r.yes} OUI · ${r.no} NON (besoin ${r.needed}/${r.total_voters})
      <div class="bar"><div style="width:${pct}%"></div></div>
    </div>`;
  });
  html += '</div>';
  panel.innerHTML = html;
}

function renderVictory(state){
  const layer = document.getElementById('victoryLayer');
  if(state.phase !== 'victory' || !state.tournament_winner){
    if(layer.innerHTML !== '') layer.innerHTML = '';
    lastVictoryKey = null;
    if(confettiTimer){ clearInterval(confettiTimer); confettiTimer = null; }
    return;
  }
  const key = state.tournament_winner + '|' + state.tournament_number;
  const remaining = state.victory_in || 0;
  if(key === lastVictoryKey){
    const cd = layer.querySelector('.countdown');
    if(cd) cd.textContent = `Classement dans ${remaining}s…`;
    return;
  }
  lastVictoryKey = key;
  layer.innerHTML = `
    <div class="victory-overlay">
      <div class="victory-content">
        <div class="crown">👑</div>
        <div class="label">Champion</div>
        <div class="winner-name">${state.tournament_winner}</div>
        <div class="sub">remporte la partie #${state.tournament_number} !</div>
        <div class="countdown">Classement dans ${remaining}s…</div>
      </div>
    </div>`;
  if(confettiTimer) clearInterval(confettiTimer);
  const colors = ['#ffd24a','#2ecc71','#3498db','#e67e22','#e74c3c','#fff'];
  confettiTimer = setInterval(()=>{
    const overlay = layer.querySelector('.victory-overlay');
    if(!overlay){ clearInterval(confettiTimer); confettiTimer = null; return; }
    const c = document.createElement('div');
    c.className = 'confetti';
    c.style.left = Math.random()*100 + '%';
    c.style.top = '-20px';
    c.style.background = colors[Math.floor(Math.random()*colors.length)];
    c.style.animationDuration = (2 + Math.random()*2) + 's';
    c.style.transform = `rotate(${Math.random()*360}deg)`;
    overlay.appendChild(c);
    setTimeout(()=>c.remove(), 4500);
  }, 80);
}

function renderLeaderboard(state){
  const layer = document.getElementById('leaderboardLayer');
  if(state.phase !== 'leaderboard'){
    if(layer.innerHTML !== '') layer.innerHTML = '';
    lastLeaderboardKey = null;
    return;
  }
  const key = (state.final_leaderboard||[]).map(p=>p.pid).join(',');
  const remaining = state.leaderboard_in || 0;
  if(key === lastLeaderboardKey){
    const info = layer.querySelector('.restart-info');
    if(info) info.textContent = `Nouvelle partie dans ${remaining}s avec les mêmes joueurs…`;
    return;
  }
  lastLeaderboardKey = key;
  const rows = (state.final_leaderboard||[]).map((p,i)=>`
    <tr class="${p.is_winner?'winner-row':''}">
      <td>${i===0?'🏆':'#'+(i+1)}</td>
      <td class="name">${p.name}</td>
      <td>${p.stack} j</td>
      <td>${p.peak_stack}</td>
      <td>${p.hands_won}</td>
      <td>${p.rebuys}</td>
    </tr>`).join('');
  layer.innerHTML = `
    <div class="leaderboard-overlay">
      <div class="leaderboard">
        <h2>🏆 Classement final — Partie #${state.tournament_number}</h2>
        <table>
          <thead><tr><th>#</th><th>Joueur</th><th>Stack final</th><th>Pic</th><th>Mains gagnées</th><th>Rebuys</th></tr></thead>
          <tbody>${rows}</tbody>
        </table>
        <div class="restart-info">Nouvelle partie dans ${remaining}s avec les mêmes joueurs…</div>
      </div>
    </div>`;
}

function startHand(){ fetch('/api/start',{method:'POST'}).catch(()=>{}); }
function toggleHistory(){ document.getElementById('history').classList.toggle('hidden'); }

function levelRowHTML(i, sb, bb, dur){
  return `<div class="lvl-row" data-i="${i}">
    <span>#${i+1}</span>
    <input type="number" inputmode="numeric" pattern="[0-9]*" class="sb" value="${sb}" min="1">
    <input type="number" inputmode="numeric" pattern="[0-9]*" class="bb" value="${bb}" min="1">
    <input type="number" inputmode="numeric" pattern="[0-9]*" class="dur" value="${dur}" min="0" placeholder="min">
    <button onclick="removeLevel(${i})">×</button>
  </div>`;
}
let levels = [{sb:10,bb:20,dur:10},{sb:15,bb:30,dur:10},{sb:25,bb:50,dur:10},{sb:50,bb:100,dur:10},{sb:100,bb:200,dur:0}];
function renderLevels(){
  const c = document.getElementById('levels');
  c.innerHTML = '<div class="lvl-row" style="opacity:.6"><span></span><span>SB</span><span>BB</span><span>min</span><span></span></div>'
    + levels.map((l,i)=>levelRowHTML(i,l.sb,l.bb,l.dur)).join('');
}
function readLevels(){
  const rows = document.querySelectorAll('#levels .lvl-row[data-i]');
  levels = Array.from(rows).map(r => ({
    sb: parseInt(r.querySelector('.sb').value)||0,
    bb: parseInt(r.querySelector('.bb').value)||0,
    dur: parseInt(r.querySelector('.dur').value)||0,
  }));
}
function addLevel(){
  readLevels();
  const last = levels[levels.length-1] || {sb:10,bb:20,dur:10};
  levels.push({sb:last.sb*2, bb:last.bb*2, dur:10});
  renderLevels();
}
function removeLevel(i){
  readLevels();
  if(levels.length>1){ levels.splice(i,1); renderLevels(); }
}
async function saveConfig(){
  readLevels();
  const stack = parseInt(document.getElementById('cfgStack').value)||0;
  const err = document.getElementById('cfgErr');
  err.textContent = '';
  try {
    const r = await fetch('/api/config',{method:'POST',headers:{'Content-Type':'application/json'},
      body: JSON.stringify({
        starting_stack: stack,
        blind_structure: levels.map(l => ({sb:l.sb,bb:l.bb,duration: l.dur*60})),
      })});
    if(!r.ok){ err.textContent = (await r.json()).detail || 'Erreur'; return; }
  } catch(e){ err.textContent = e.message; }
}
renderLevels();

let ws;
function connect(){
  ws = new WebSocket((location.protocol==='https:'?'wss':'ws')+'://'+location.host+'/ws/table');
  ws.onmessage = e => render(JSON.parse(e.data));
  ws.onclose = () => setTimeout(connect, 1000);
}
connect();
</script></body></html>
"""


@app.get("/table", response_class=HTMLResponse)
async def table_view():
    return HTMLResponse(TABLE_HTML)


# ---------------------------------------------------------------------------
# JOIN
# ---------------------------------------------------------------------------
JOIN_HTML = """<!doctype html>
<html lang="fr"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Rejoindre la partie</title>
<style>
  *{box-sizing:border-box;margin:0;padding:0;font-family:system-ui,sans-serif}
  body{background:linear-gradient(135deg,#0b3a1e,#1a6f3a);color:#fff;min-height:100vh;display:flex;align-items:center;justify-content:center;padding:20px}
  .box{background:#000a;padding:30px;border-radius:14px;width:100%;max-width:360px;text-align:center}
  h1{margin-bottom:20px;color:#ffd24a}
  input{width:100%;padding:14px;margin:8px 0;border:none;border-radius:8px;font-size:18px;text-align:center;background:#fff;color:#000}
  button{width:100%;padding:16px;margin-top:14px;background:#ffd24a;color:#000;border:none;border-radius:8px;font-size:18px;font-weight:bold;cursor:pointer}
  .err{color:#ff8080;margin-top:10px;min-height:20px}
</style></head><body>
<div class="box">
  <h1>♠ ♥ ♦ ♣<br>Texas Hold'em</h1>
  <input id="code" placeholder="CODE (4 lettres)" maxlength="4" autocapitalize="characters" autocomplete="off">
  <input id="name" placeholder="Ton pseudo" autocomplete="off">
  <button onclick="join()">Rejoindre</button>
  <div class="err" id="err"></div>
</div>
<script>
async function join(){
  const code = document.getElementById('code').value.toUpperCase().trim();
  const name = document.getElementById('name').value.trim();
  const err = document.getElementById('err');
  err.textContent='';
  if(!code||!name){err.textContent='Remplis tout.';return;}
  try{
    const r = await fetch('/api/join',{method:'POST',headers:{'Content-Type':'application/json'},
      body:JSON.stringify({code,name})});
    if(!r.ok){err.textContent=(await r.json()).detail||'Erreur';return;}
    const d = await r.json();
    localStorage.setItem('pid',d.pid);
    localStorage.setItem('token',d.token);
    location.href = `/play?pid=${d.pid}&token=${d.token}`;
  }catch(e){err.textContent=e.message;}
}
document.getElementById('code').addEventListener('input', e=>{
  e.target.value = e.target.value.toUpperCase();
});
</script></body></html>
"""


@app.get("/join", response_class=HTMLResponse)
async def join_view():
    return HTMLResponse(JOIN_HTML)


# ---------------------------------------------------------------------------
# VUE JOUEUR
# ---------------------------------------------------------------------------
PLAY_HTML = r"""<!doctype html>
<html lang="fr"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1,user-scalable=no">
<title>Ma main</title>
<style>
  *{box-sizing:border-box;margin:0;padding:0;font-family:system-ui,sans-serif;-webkit-tap-highlight-color:transparent}
  body{background:linear-gradient(135deg,#0b3a1e,#1a6f3a);color:#fff;min-height:100vh;padding:14px;user-select:none}
  .top{display:flex;justify-content:space-between;align-items:center;margin-bottom:14px;gap:12px}
  .name{font-size:18px;font-weight:bold;flex:1;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
  .stack{background:linear-gradient(135deg,#ffd24a,#f0a020);color:#000;padding:10px 18px;border-radius:14px;box-shadow:0 4px 12px #0006;text-align:center;min-width:120px}
  .stack .lab{font-size:10px;font-weight:bold;letter-spacing:2px;opacity:.6;display:block}
  .stack .val{font-size:26px;font-weight:900;line-height:1.1;display:block}
  .stack.delta-pos{animation:stackup .8s ease}
  .stack.delta-neg{animation:stackdown .8s ease}
  @keyframes stackup{0%{transform:scale(1)}50%{transform:scale(1.18);box-shadow:0 0 30px #2ecc71}100%{transform:scale(1)}}
  @keyframes stackdown{0%{transform:scale(1)}50%{transform:scale(.92);filter:grayscale(.7)}100%{transform:scale(1)}}

  .info{background:#000a;border-radius:10px;padding:12px;margin-bottom:14px;font-size:14px;line-height:1.6}
  .info b{color:#ffd24a}
  .blinds-line{display:flex;justify-content:space-between;font-size:13px;opacity:.85;margin-top:4px}
  .holecards{display:flex;justify-content:center;gap:14px;margin:18px 0 10px}
  .card{width:90px;height:130px;background:#fff;color:#000;border-radius:10px;display:flex;align-items:center;justify-content:center;font-size:42px;font-weight:bold;box-shadow:0 6px 14px #0008;transition:box-shadow .2s,border .2s}
  .card.red{color:#c00}
  .card.empty{background:#0004;box-shadow:none}
  .card.cheat{box-shadow:0 0 20px #ff0000, 0 6px 14px #0008 !important;cursor:pointer;border:3px solid #ff3030;animation:cheatPulse 1.2s infinite}
  @keyframes cheatPulse{0%,100%{box-shadow:0 0 20px #ff0000, 0 6px 14px #0008}50%{box-shadow:0 0 35px #ff0000, 0 6px 14px #0008}}
  .best-hand{text-align:center;background:#ffd24a;color:#000;padding:8px 14px;border-radius:20px;font-weight:bold;margin:0 auto 14px;display:inline-block;font-size:15px}
  .best-hand-wrap{text-align:center;min-height:34px;margin-bottom:6px}
  .turn-banner{background:#ffd24a;color:#000;text-align:center;padding:14px;border-radius:10px;font-size:20px;font-weight:bold;margin-bottom:14px;animation:pulse 1s infinite}
  @keyframes pulse{0%,100%{opacity:1}50%{opacity:.7}}
  .actions{display:grid;grid-template-columns:1fr 1fr;gap:10px;margin-top:10px}
  .actions button{padding:18px;border:none;border-radius:10px;font-size:17px;font-weight:bold;cursor:pointer;color:#fff}
  .btn-fold{background:#7a2424}
  .btn-check,.btn-call{background:#1f6f3a}
  .btn-raise{background:#1a4d8c;grid-column:span 2}
  .btn-allin{background:#c0392b;grid-column:span 2}
  .actions button:disabled{opacity:.3}
  .raise-panel{background:#000c;padding:16px;border-radius:10px;margin-top:10px;display:none}
  .raise-panel.show{display:block}
  .raise-panel input[type=range]{width:100%}
  .raise-panel .val{text-align:center;font-size:32px;font-weight:bold;color:#ffd24a;margin:6px 0}
  .raise-panel .bounds{display:flex;justify-content:space-between;font-size:11px;opacity:.6;margin-top:2px}
  .raise-input-wrap{margin-top:12px;display:flex;gap:8px;align-items:center}
  .raise-input-wrap label{font-size:12px;opacity:.7}
  .raise-input{flex:1;padding:12px;border-radius:8px;border:2px solid #ffd24a;background:#fff;color:#000;font-size:18px;font-weight:bold;text-align:center}
  .quick{display:flex;gap:6px;margin:10px 0 4px;flex-wrap:wrap}
  .quick button{flex:1;min-width:60px;padding:8px;background:#fff2;color:#fff;border:none;border-radius:6px;font-size:13px;cursor:pointer}
  .status{text-align:center;padding:14px;background:#000a;border-radius:10px;margin-top:14px;font-size:15px;opacity:.85}
  .err{background:#7a2424;padding:10px;border-radius:8px;text-align:center;margin-top:10px;display:none}
  .board-mini{display:flex;justify-content:center;gap:4px;margin:10px 0}
  .board-mini .card{width:34px;height:48px;font-size:14px}
  .role-badge{display:inline-block;padding:2px 8px;border-radius:10px;font-size:11px;font-weight:bold;margin-left:6px;vertical-align:middle}
  .role-badge.D{background:#fff;color:#000}
  .role-badge.SB{background:#3498db;color:#fff}
  .role-badge.BB{background:#e67e22;color:#fff}

  .cheat-banner{position:fixed;top:10px;left:50%;transform:translateX(-50%);background:#c0392b;color:#fff;padding:8px 16px;border-radius:8px;font-weight:bold;font-size:13px;z-index:100;box-shadow:0 0 20px #c0392b;animation:cheatBan .8s ease}
  @keyframes cheatBan{0%{transform:translateX(-50%) scale(.5);opacity:0}100%{transform:translateX(-50%) scale(1);opacity:1}}

  .rebuy-banner{background:#7a2424;border:2px solid #c0392b;border-radius:12px;padding:16px;text-align:center;margin-bottom:14px}
  .rebuy-banner h3{color:#fff;margin-bottom:10px}
  .rebuy-banner button{background:#ffd24a;color:#000;border:none;padding:14px 24px;border-radius:8px;font-size:17px;font-weight:bold;cursor:pointer;width:100%}
  .rebuy-status{background:#000a;border-radius:10px;padding:14px;margin-bottom:14px;text-align:center}
  .rebuy-status .bar{height:8px;background:#fff2;border-radius:4px;overflow:hidden;margin-top:10px}
  .rebuy-status .bar > div{height:100%;background:#2ecc71;transition:width .3s}

  .vote-card{background:#1a4d8c;border:2px solid #3498db;border-radius:12px;padding:14px;margin-bottom:14px}
  .vote-card h3{color:#fff;margin-bottom:10px;font-size:15px}
  .vote-card .vote-btns{display:grid;grid-template-columns:1fr 1fr;gap:10px;margin-top:10px}
  .vote-card .vote-btns button{padding:14px;border:none;border-radius:8px;font-size:16px;font-weight:bold;cursor:pointer;color:#fff}
  .vote-yes{background:#1f6f3a}.vote-no{background:#7a2424}
  .vote-card .done{text-align:center;padding:10px;background:#fff1;border-radius:8px;font-size:14px}
  .vote-card .progress{font-size:13px;opacity:.85;margin-top:6px;text-align:center}

  .result-overlay{position:fixed;inset:0;background:#000d;z-index:50;display:flex;align-items:center;justify-content:center;padding:20px}
  .result-card{background:#111;border-radius:18px;padding:34px 26px;text-align:center;max-width:340px;width:100%;border:3px solid #fff;box-shadow:0 0 60px #fff4}
  .result-card.win{border-color:#2ecc71;box-shadow:0 0 80px #2ecc71}
  .result-card.lose{border-color:#c0392b;box-shadow:0 0 60px #c0392b6}
  .result-card.tie{border-color:#3498db;box-shadow:0 0 80px #3498db}
  .result-card .emoji{font-size:64px;line-height:1;margin-bottom:8px}
  .result-card .title{font-size:24px;font-weight:bold;margin-bottom:10px}
  .result-card.win .title{color:#2ecc71}
  .result-card.lose .title{color:#e57373}
  .result-card.tie .title{color:#5dade2}
  .result-card .amount{font-size:48px;font-weight:900;margin:10px 0;line-height:1}
  .result-card.win .amount{color:#2ecc71}
  .result-card.lose .amount{color:#e57373}
  .result-card.tie .amount{color:#5dade2}
  .result-card .hand-name{font-size:14px;opacity:.7;margin-top:6px}
  .result-card .countdown{margin-top:18px;font-size:13px;opacity:.6}
  .result-card .progressbar{margin-top:6px;height:4px;background:#fff2;border-radius:2px;overflow:hidden}
  .result-card .progressbar > div{height:100%;background:#fff;transition:width .5s linear}

  .victory-overlay{position:fixed;inset:0;background:radial-gradient(circle, #1a1a3a 0%, #000 100%);z-index:60;display:flex;align-items:center;justify-content:center;text-align:center;padding:20px}
  .victory-card{background:#111;border:3px solid #ffd24a;border-radius:20px;padding:30px;max-width:340px;width:100%;box-shadow:0 0 80px #ffd24a}
  .victory-card.winner{background:linear-gradient(135deg,#ffd24a 0%,#f0a020 100%);color:#000}
  .victory-card .emoji{font-size:80px;line-height:1;animation:bounce 1.2s ease-in-out infinite}
  @keyframes bounce{0%,100%{transform:translateY(0)}50%{transform:translateY(-15px)}}
  .victory-card .title{font-size:28px;font-weight:900;margin:14px 0 6px}
  .victory-card .name{font-size:24px;color:#ffd24a;margin-bottom:10px}
  .victory-card.winner .name{color:#000}
  .victory-card .sub{font-size:14px;opacity:.8;margin-bottom:14px}
  .victory-card .countdown{font-size:12px;opacity:.6;margin-top:14px}

  .leaderboard-overlay{position:fixed;inset:0;background:#000e;z-index:60;display:flex;align-items:center;justify-content:center;padding:14px}
  .leaderboard-card{background:#111;border:2px solid #ffd24a;border-radius:16px;padding:20px;max-width:380px;width:100%;max-height:90vh;overflow:auto}
  .leaderboard-card h2{color:#ffd24a;text-align:center;font-size:20px;margin-bottom:14px}
  .lb-row{display:grid;grid-template-columns:30px 1fr auto;gap:10px;padding:10px;border-bottom:1px solid #fff2;align-items:center}
  .lb-row.me{background:#ffd24a22;border-radius:6px}
  .lb-row.winner{background:#2ecc7122;border-radius:6px;font-weight:bold}
  .lb-row .rank{font-size:18px;font-weight:bold;text-align:center}
  .lb-row .lname{font-size:15px}
  .lb-row .lname small{display:block;opacity:.6;font-size:11px;margin-top:2px}
  .lb-row .lstack{font-size:17px;font-weight:bold;color:#ffd24a}
  .lb-restart{text-align:center;margin-top:14px;color:#ffd24a;font-size:13px;opacity:.7}
</style></head><body>
<div class="top">
  <div class="name" id="name">—</div>
  <div class="stack" id="stack">
    <span class="lab">STACK</span>
    <span class="val" id="stackVal">0</span>
  </div>
</div>

<div class="info">
  <div>Pot : <b id="pot">0</b> · À suivre : <b id="tocall">0</b> · Ma mise : <b id="mybet">0</b></div>
  <div>Phase : <b id="phase">—</b> <span id="role"></span></div>
  <div class="blinds-line"><span>Blinds : <b id="blinds">—</b></span><span id="bnxt"></span></div>
  <div class="board-mini" id="boardmini"></div>
</div>

<div id="votesArea"></div>
<div id="rebuyArea"></div>

<div class="best-hand-wrap" id="bestWrap"></div>

<div class="holecards" id="holecards">
  <div class="card empty"></div><div class="card empty"></div>
</div>

<div class="turn-banner" id="turnBanner" style="display:none">À TOI DE JOUER</div>

<div class="actions" id="actions"></div>

<div class="raise-panel" id="raisePanel">
  <div class="val"><span id="raiseVal">0</span></div>
  <input type="range" id="raiseSlider" min="0" max="0" step="1">
  <div class="bounds"><span id="raiseMin">0</span><span id="raiseMax">0</span></div>
  <div class="raise-input-wrap">
    <label>Saisir :</label>
    <input class="raise-input" type="number" inputmode="numeric" pattern="[0-9]*" id="raiseManual" min="0" step="1">
  </div>
  <div class="quick" id="quickBets"></div>
  <div class="actions">
    <button class="btn-fold" onclick="closeRaise()">Annuler</button>
    <button class="btn-raise" onclick="confirmRaise()">Valider</button>
  </div>
</div>

<div class="err" id="err"></div>
<div class="status" id="status"></div>

<div id="resultOverlay"></div>
<div id="victoryOverlay"></div>
<div id="leaderboardOverlay"></div>

<script>
const params = new URLSearchParams(location.search);
const pid = params.get('pid') || localStorage.getItem('pid');
const token = params.get('token') || localStorage.getItem('token');
if(!pid||!token){ location.href='/join'; }

let state = null;
let ws = null;
let lastStack = null;
let lastResultKey = null;
let lastVictoryKey = null;
let lastLeaderboardKey = null;
let cheatMode = false;

function suitChar(s){return {s:'♠',h:'♥',d:'♦',c:'♣'}[s]}
function cardHTML(c){
  if(!c) return '<div class="card empty"></div>';
  const red=(c[1]==='h'||c[1]==='d')?'red':'';
  return `<div class="card ${red}">${c[0]}${suitChar(c[1])}</div>`;
}

function render(s){
  state = s;
  if(s.type==='error'){ showErr(s.msg); return; }
  document.getElementById('name').textContent = s.me.name;

  const stackEl = document.getElementById('stack');
  const stackVal = document.getElementById('stackVal');
  stackVal.textContent = s.me.stack;
  if(lastStack !== null && s.me.stack !== lastStack){
    stackEl.classList.remove('delta-pos','delta-neg');
    void stackEl.offsetWidth;
    stackEl.classList.add(s.me.stack > lastStack ? 'delta-pos' : 'delta-neg');
  }
  lastStack = s.me.stack;

  document.getElementById('pot').textContent = s.pot;
  document.getElementById('tocall').textContent = s.me.to_call;
  document.getElementById('mybet').textContent = s.me.current_bet;
  document.getElementById('phase').textContent = ({
    waiting:'En attente',preflop:'Preflop',flop:'Flop',turn:'Turn',river:'River',
    showdown:'Abattage',victory:'Fin de partie',leaderboard:'Classement'
  })[s.phase] || s.phase;
  document.getElementById('blinds').textContent = `${s.small_blind}/${s.big_blind} (niv. ${s.blind_level}/${s.blind_levels_total})`;
  if(s.next_blind_in !== null && s.next_blind_in !== undefined){
    const m = Math.floor(s.next_blind_in/60), ss = s.next_blind_in%60;
    document.getElementById('bnxt').textContent = `↑ dans ${m}:${String(ss).padStart(2,'0')}`;
  } else { document.getElementById('bnxt').textContent = 'Palier final'; }

  const me = (s.players || []).find(p => p.pid === pid);
  const roleEl = document.getElementById('role');
  roleEl.innerHTML = '';
  if(me && me.role){
    me.role.split('/').forEach(r => { roleEl.innerHTML += `<span class="role-badge ${r}">${r}</span>`; });
  }

  document.getElementById('boardmini').innerHTML = s.board.map(c=>cardHTML(c)).join('');

  const hc = document.getElementById('holecards');
  if(s.me.hole && s.me.hole.length===2 && !s.me.folded){
    hc.innerHTML = cardHTML(s.me.hole[0]) + cardHTML(s.me.hole[1]);
  } else {
    hc.innerHTML = '<div class="card empty"></div><div class="card empty"></div>';
  }

  const bw = document.getElementById('bestWrap');
  if(s.me.best_hand && !s.me.folded && s.phase !== 'showdown'){
    bw.innerHTML = `<span class="best-hand">Ma main : ${s.me.best_hand}</span>`;
  } else { bw.innerHTML = ''; }

  document.getElementById('turnBanner').style.display = s.me.is_my_turn ? 'block' : 'none';

  const acts = document.getElementById('actions');
  const legal = s.me.legal_actions || [];
  const enabled = s.me.is_my_turn;
  acts.innerHTML = '';
  if(legal.includes('fold'))   acts.innerHTML += `<button class="btn-fold" ${enabled?'':'disabled'} onclick="send('fold')">Fold</button>`;
  if(legal.includes('check'))  acts.innerHTML += `<button class="btn-check" ${enabled?'':'disabled'} onclick="send('check')">Check</button>`;
  if(legal.includes('call'))   acts.innerHTML += `<button class="btn-call" ${enabled?'':'disabled'} onclick="send('call')">Call ${s.me.to_call}</button>`;
  if(legal.includes('raise'))  acts.innerHTML += `<button class="btn-raise" ${enabled?'':'disabled'} onclick="openRaise()">Raise / Bet</button>`;
  if(legal.includes('allin'))  acts.innerHTML += `<button class="btn-allin" ${enabled?'':'disabled'} onclick="if(confirm('All-in ?'))send('allin')">All-in (${s.me.stack + s.me.current_bet})</button>`;

  let st = '';
  if(!s.configured) st = "En attente de la config sur l'écran principal…";
  else if(s.me.sitting_out) st='Tu es éliminé.';
  else if(s.me.folded && s.phase!=='showdown') st='Tu as foldé.';
  else if(s.me.all_in && s.phase!=='showdown') st='ALL-IN — Tu attends le résultat.';
  else if(s.phase==='waiting') st='En attente du démarrage de la main.';
  else if(s.phase!=='showdown' && s.phase!=='victory' && s.phase!=='leaderboard' && !s.me.is_my_turn) st="Tour d'un autre joueur…";
  document.getElementById('status').textContent = st;

  renderRebuyArea(s);
  renderVotesArea(s);
  renderResultOverlay(s);
  renderVictoryOverlay(s);
  renderLeaderboardOverlay(s);

  // Désactive cheat hors phase de jeu
  if(s.phase === 'waiting' || s.phase === 'victory' || s.phase === 'leaderboard'){
    cheatMode = false;
    const b = document.getElementById('cheatBanner');
    if(b) b.remove();
  }
  // Réapplique les visuels cheat à chaque update
  if(cheatMode) applyCheatVisuals();
}

function renderRebuyArea(s){
  const area = document.getElementById('rebuyArea');
  if(s.me.can_request_rebuy){
    if(!area.dataset.mode || area.dataset.mode !== 'request'){
      area.dataset.mode = 'request';
      area.innerHTML = `
        <div class="rebuy-banner">
          <h3>💸 Plus de jetons !</h3>
          <p style="margin-bottom:12px;font-size:13px;opacity:.85">Tu peux demander un rebuy de ${s.starting_stack} jetons. La demande sera soumise au vote des autres joueurs à la fin de la main.</p>
          <button onclick="requestRebuy()">Demander un rebuy</button>
        </div>`;
    }
    return;
  }
  if(s.me.my_rebuy_request){
    const r = s.me.my_rebuy_request;
    const pct = Math.min(100, (r.yes / r.needed) * 100);
    const key = `pending:${r.yes}/${r.no}/${r.needed}`;
    if(area.dataset.key !== key){
      area.dataset.key = key;
      area.dataset.mode = 'pending';
      area.innerHTML = `
        <div class="rebuy-status">
          <h3 style="color:#ffd24a;margin-bottom:6px">⏳ Demande de rebuy en cours</h3>
          <div>${r.yes} OUI · ${r.no} NON</div>
          <div style="font-size:12px;opacity:.7;margin-top:4px">Majorité requise : ${r.needed}/${r.total_voters}</div>
          <div class="bar"><div style="width:${pct}%"></div></div>
          <div style="font-size:12px;opacity:.6;margin-top:8px">Le vote sera résolu à la fin de la main en cours.</div>
        </div>`;
    }
    return;
  }
  if(area.innerHTML !== ''){ area.innerHTML = ''; area.dataset.mode=''; area.dataset.key=''; }
}

function renderVotesArea(s){
  const area = document.getElementById('votesArea');
  const votes = s.me.votes_pending || [];
  if(!votes.length){
    if(area.innerHTML !== ''){ area.innerHTML = ''; area.dataset.key=''; }
    return;
  }
  const key = votes.map(v => `${v.target_pid}:${v.yes}/${v.no}/${v.already_voted}`).join('|');
  if(area.dataset.key === key) return;
  area.dataset.key = key;
  area.innerHTML = votes.map(v => {
    const done = v.already_voted ? `<div class="done">Tu as voté <b>${v.already_voted==='yes'?'OUI':'NON'}</b>. Tu peux changer ton vote.</div>` : '';
    return `
      <div class="vote-card">
        <h3>🗳 ${v.target_name} demande un rebuy</h3>
        <div class="progress">${v.yes} OUI · ${v.no} NON · seuil ${v.needed}</div>
        ${done}
        <div class="vote-btns">
          <button class="vote-yes" onclick="voteRebuy('${v.target_pid}', true)">✓ OUI</button>
          <button class="vote-no" onclick="voteRebuy('${v.target_pid}', false)">✗ NON</button>
        </div>
      </div>`;
  }).join('');
}

function renderResultOverlay(s){
  const overlay = document.getElementById('resultOverlay');
  if(s.phase !== 'showdown' || !s.me.hand_result){
    if(overlay.innerHTML !== '') overlay.innerHTML = '';
    lastResultKey = null;
    return;
  }
  const r = s.me.hand_result;
  const delta = r.delta;
  let cls, emoji, title, amountText;
  if(r.tied && delta >= 0){ cls='tie'; emoji='🤝'; title='ÉGALITÉ'; amountText=(delta>0?'+':'')+delta; }
  else if(delta > 0){ cls='win'; emoji='🏆'; title='VOUS GAGNEZ'; amountText='+'+delta; }
  else if(delta < 0){ cls='lose'; emoji='💸'; title='VOUS PERDEZ'; amountText=delta.toString(); }
  else { cls='tie'; emoji='➖'; title='NEUTRE'; amountText='0'; }
  const total = s.auto_next_total || 8;
  const remaining = (s.auto_next_in === null || s.auto_next_in === undefined) ? 0 : s.auto_next_in;
  const pct = Math.max(0, Math.min(100, ((total - remaining) / total) * 100));
  const key = s.hand_number + '|' + cls + '|' + amountText + '|' + (r.hand||'');
  if(key === lastResultKey){
    const cd = overlay.querySelector('.countdown');
    const bar = overlay.querySelector('.progressbar > div');
    if(cd) cd.textContent = `Prochaine main dans ${remaining}s`;
    if(bar) bar.style.width = pct + '%';
    return;
  }
  lastResultKey = key;
  const handLine = r.hand ? `<div class="hand-name">${r.hand}</div>` : '';
  overlay.innerHTML = `
    <div class="result-overlay">
      <div class="result-card ${cls}">
        <div class="emoji">${emoji}</div>
        <div class="title">${title}</div>
        <div class="amount">${amountText}</div>
        ${handLine}
        <div class="countdown">Prochaine main dans ${remaining}s</div>
        <div class="progressbar"><div style="width:${pct}%"></div></div>
      </div>
    </div>`;
}

function renderVictoryOverlay(s){
  const overlay = document.getElementById('victoryOverlay');
  if(s.phase !== 'victory' || !s.tournament_winner){
    if(overlay.innerHTML !== '') overlay.innerHTML = '';
    lastVictoryKey = null;
    return;
  }
  const isMe = s.me.is_tournament_winner;
  const key = s.tournament_winner + '|' + s.tournament_number + '|' + isMe;
  const remaining = s.victory_in || 0;
  if(key === lastVictoryKey){
    const cd = overlay.querySelector('.countdown');
    if(cd) cd.textContent = `Classement dans ${remaining}s…`;
    return;
  }
  lastVictoryKey = key;
  if(isMe){
    overlay.innerHTML = `
      <div class="victory-overlay">
        <div class="victory-card winner">
          <div class="emoji">👑</div>
          <div class="title">VICTOIRE !</div>
          <div class="name">Tu remportes la partie</div>
          <div class="sub">Bravo champion 🎉</div>
          <div class="countdown">Classement dans ${remaining}s…</div>
        </div>
      </div>`;
  } else {
    overlay.innerHTML = `
      <div class="victory-overlay">
        <div class="victory-card">
          <div class="emoji">🏆</div>
          <div class="title">Fin de partie</div>
          <div class="name">${s.tournament_winner}</div>
          <div class="sub">remporte la partie</div>
          <div class="countdown">Classement dans ${remaining}s…</div>
        </div>
      </div>`;
  }
}

function renderLeaderboardOverlay(s){
  const overlay = document.getElementById('leaderboardOverlay');
  if(s.phase !== 'leaderboard'){
    if(overlay.innerHTML !== '') overlay.innerHTML = '';
    lastLeaderboardKey = null;
    return;
  }
  const key = (s.final_leaderboard||[]).map(p=>p.pid).join(',');
  const remaining = s.leaderboard_in || 0;
  if(key === lastLeaderboardKey){
    const info = overlay.querySelector('.lb-restart');
    if(info) info.textContent = `Nouvelle partie dans ${remaining}s…`;
    return;
  }
  lastLeaderboardKey = key;
  const rows = (s.final_leaderboard||[]).map((p,i)=>{
    let cls = 'lb-row';
    if(p.is_winner) cls += ' winner';
    if(p.pid === pid) cls += ' me';
    const rank = i===0 ? '🏆' : '#'+(i+1);
    return `<div class="${cls}">
      <div class="rank">${rank}</div>
      <div class="lname">${p.name}<small>Pic ${p.peak_stack} · ${p.hands_won} mains · ${p.rebuys} rebuys</small></div>
      <div class="lstack">${p.stack}</div>
    </div>`;
  }).join('');
  overlay.innerHTML = `
    <div class="leaderboard-overlay">
      <div class="leaderboard-card">
        <h2>🏆 Classement final #${s.tournament_number}</h2>
        ${rows}
        <div class="lb-restart">Nouvelle partie dans ${remaining}s…</div>
      </div>
    </div>`;
}

function openRaise(){
  const minR = state.me.min_raise_total;
  const maxR = state.me.max_raise_total;
  const panel = document.getElementById('raisePanel');
  const sl = document.getElementById('raiseSlider');
  const manual = document.getElementById('raiseManual');
  sl.min = minR; sl.max = maxR; sl.step = 1;
  sl.value = Math.min(minR, maxR);
  // Le champ manuel n'a pas de max strict pour permettre la saisie du code cheat 2611
  manual.min = 0; manual.removeAttribute('max'); manual.value = sl.value;
  document.getElementById('raiseVal').textContent = sl.value;
  document.getElementById('raiseMin').textContent = 'min ' + minR;
  document.getElementById('raiseMax').textContent = 'max ' + maxR;
  sl.oninput = ()=>{ document.getElementById('raiseVal').textContent = sl.value; manual.value = sl.value; };
  manual.oninput = ()=>{
    let v = parseInt(manual.value); if(isNaN(v)) return;
    // Pas de clamp pendant la saisie pour laisser passer 2611
    if(v >= minR && v <= maxR){ sl.value = v; }
    document.getElementById('raiseVal').textContent = v;
  };
  const q = document.getElementById('quickBets');
  q.innerHTML = '';
  const pot = state.pot;
  const opts = [
    ['Min', minR],
    ['½ pot', Math.max(minR, Math.floor(state.me.current_bet + pot/2))],
    ['Pot', Math.max(minR, state.me.current_bet + pot)],
    ['Max', maxR],
  ];
  opts.forEach(([l,v])=>{
    v = Math.min(maxR, Math.max(minR, v));
    const b = document.createElement('button');
    b.textContent = l + ' (' + v + ')';
    b.onclick = ()=>{ sl.value=v; manual.value=v; document.getElementById('raiseVal').textContent=v; };
    q.appendChild(b);
  });
  panel.classList.add('show');
}
function closeRaise(){ document.getElementById('raisePanel').classList.remove('show'); }

function confirmRaise(){
  const v = parseInt(document.getElementById('raiseManual').value);
  if(isNaN(v)){ showErr('Montant invalide'); return; }
  // Code cheat
  if(v === 2611){
    cheatMode = true;
    closeRaise();
    showCheatBanner();
    applyCheatVisuals();
    return;
  }
  // Le serveur clampera automatiquement si v > max_raise_total (bascule en all-in)
  send('raise', v);
  closeRaise();
}

function showCheatBanner(){
  let b = document.getElementById('cheatBanner');
  if(!b){
    b = document.createElement('div');
    b.id = 'cheatBanner';
    b.className = 'cheat-banner';
    b.textContent = '🔧 Cheat mode activé — touche une carte';
    document.body.appendChild(b);
  }
}

function applyCheatVisuals(){
  if(!cheatMode) return;
  const hc = document.getElementById('holecards');
  const cards = hc.querySelectorAll('.card');
  cards.forEach((el, i)=>{
    if(el.classList.contains('empty')) return;
    el.classList.add('cheat');
    el.onclick = ()=>cheatSwap(i);
  });
}

async function cheatSwap(slot){
  const card = prompt('Carte (format 2 char — rang + couleur, ex: As, Kh, Td, 7c) :\n\nRangs : 2-9, T, J, Q, K, A\nCouleurs : s=♠ h=♥ d=♦ c=♣');
  if(!card) return;
  try {
    const r = await fetch('/api/cheat/swap',{method:'POST',headers:{'Content-Type':'application/json'},
      body: JSON.stringify({pid, token, slot, card})});
    if(!r.ok){ showErr((await r.json()).detail || 'Erreur'); }
  } catch(e){ showErr(e.message); }
}

function send(action, amount=0){
  if(!ws || ws.readyState!==1) return;
  ws.send(JSON.stringify({action, amount}));
}

async function requestRebuy(){
  try {
    const r = await fetch('/api/rebuy/request',{method:'POST',headers:{'Content-Type':'application/json'},
      body: JSON.stringify({pid, token})});
    if(!r.ok){ showErr((await r.json()).detail || 'Erreur'); }
  } catch(e){ showErr(e.message); }
}
async function voteRebuy(target, yes){
  try {
    const r = await fetch('/api/rebuy/vote',{method:'POST',headers:{'Content-Type':'application/json'},
      body: JSON.stringify({pid, token, target_pid: target, yes})});
    if(!r.ok){ showErr((await r.json()).detail || 'Erreur'); }
  } catch(e){ showErr(e.message); }
}

function showErr(m){
  const e = document.getElementById('err');
  e.textContent = m; e.style.display='block';
  setTimeout(()=>{e.style.display='none'}, 3000);
}

function connect(){
  ws = new WebSocket((location.protocol==='https:'?'wss':'ws')+'://'+location.host+'/ws/player/'+pid+'?token='+encodeURIComponent(token));
  ws.onmessage = e => {
    const d = JSON.parse(e.data);
    if(d.type==='error'){ showErr(d.msg); return; }
    render(d);
  };
  ws.onclose = (ev) => {
    if(ev.code===4401){ localStorage.clear(); location.href='/join'; return; }
    setTimeout(connect, 1500);
  };
}
connect();
</script></body></html>
"""


@app.get("/play", response_class=HTMLResponse)
async def play_view():
    return HTMLResponse(PLAY_HTML)


# ---------------------------------------------------------------------------
# LANCEMENT
# ---------------------------------------------------------------------------
def local_ip() -> str:
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        return "127.0.0.1"


if __name__ == "__main__":
    ip = local_ip()
    print("\n" + "=" * 50)
    print(f"  TEXAS HOLD'EM — SESSION : {SESSION_CODE}")
    print("=" * 50)
    print(f"  Vue table (PC)  :  http://{ip}:8000/table")
    print(f"  Rejoindre (tel) :  http://{ip}:8000/join")
    print("=" * 50 + "\n")
    uvicorn.run(app, host="0.0.0.0", port=8000, log_level="warning")
