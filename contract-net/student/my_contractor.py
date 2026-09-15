"""
CPSC 370, Assignment 1: your Contract Net contractor.

Exact optimized matrix, prime, and sort executors, calibrated timing,
competitive pricing, and explicit hash risk admission. The SDK is unchanged.

    python my_contractor.py --name Team_07 --url wss://contractnet.example.com/agent

Everything you need is on `self`:

    self.estimate(task)   predicted seconds for this task on this machine
    self.queue_seconds    seconds of work you are already committed to
    self.rules            the manager's published scoring rules
    self.history          every Settlement you have received so far
    self.profit           your running profit

And on `task`:

    task.task_type        "monte_carlo_pi", "prime_count", "hash_search",
                          "sort_checksum", or "matmul_mod"
    task.params           the parameters for this instance
    task.budget           the most the manager will pay; higher bids are void
    task.deadline_s       seconds you get, measured from the moment you win
    task.work             a proportional estimate of how much work this is
"""

from __future__ import annotations

import argparse
import asyncio
from collections import deque
import hashlib
import itertools
import json
import math
import os
import random
import re
import signal
import statistics
import threading
import time
from pathlib import Path

from contractnet import Bid, Contractor, Task

try:
    import numpy as _np
except ImportError:
    _np = None


def _numpy_random(seed):
    """Move CPython's seeded MT state into NumPy, without reseeding differently."""
    state = random.Random(seed).getstate()[1]
    rng = _np.random.RandomState(0)
    rng.set_state(("MT19937", _np.asarray(state[:-1], dtype=_np.uint32), state[-1], 0, 0.0))
    return rng


def monte_carlo_fast(params):
    """Preserve Python's draws and separate binary64 products/addition."""
    samples, seed = params["samples"], params["seed"]
    if (type(samples) is not int or not 0 <= samples <= 50_000_000
            or type(seed) is not int or seed.bit_length() > 64):
        raise ValueError("Unsupported Monte Carlo parameters")
    inside = 0
    if _np is None:
        draw = random.Random(seed).random
        for _ in range(samples):
            x, y = draw(), draw()
            if x*x + y*y <= 1.0:
                inside += 1
        return inside
    rng = _numpy_random(seed)
    # Generate CPython's exact draws in native code, in bounded chunks.
    for start in range(0, samples, 65536):
        count = min(65536, samples-start)
        xy = rng.random_sample((count, 2))
        # Materialize each product before addition: no fused multiply-add,
        # different summation order, or NumPy random-number generator.
        xx = _np.multiply(xy[:, 0], xy[:, 0])
        yy = _np.multiply(xy[:, 1], xy[:, 1])
        inside += int(_np.count_nonzero(_np.add(xx, yy) <= 1.0))
    return inside


def sort_fast(params):
    """Preserve CPython Random.randrange(0, 2**31)'s rejection draws exactly."""
    n, seed = params["n"], params["seed"]
    if (type(n) is not int or not 0 <= n <= 5_000_000
            or type(seed) is not int or seed.bit_length() > 64):
        raise ValueError("Unsupported sort parameters")
    if _np is not None:
        rng = _numpy_random(seed)
        values = _np.empty(n, dtype=_np.int64)
        filled = 0
        while filled < n:
            # CPython randrange(2**31) draws 32 bits and rejects the upper half.
            # Extra draws in the final batch are unused; this RNG is task-local.
            raw = rng.randint(0, 2**32, size=min(65536, 2*(n-filled)), dtype=_np.uint32)
            accepted = raw[raw < 2**31]
            count = min(len(accepted), n-filled)
            values[filled:filled+count] = accepted[:count]
            filled += count
        values.sort()
        return _sort_checksum64(values)
    bits = random.Random(seed).getrandbits
    values = []
    append = values.append
    for _ in range(n):
        value = bits(32)
        while value >= 2**31:
            value = bits(32)
        append(value)
    values.sort()
    # Exact Python integers allow reducing the weighted sum just once.
    return sum(i * value for i, value in enumerate(values, 1)) % ((1 << 61) - 1)


def _sort_checksum64(values):
    """Internal: <=5M sorted values in [0, 2**31), accumulated exactly."""
    total = 0
    for start in range(0, len(values), 512):
        stop = min(len(values), start + 512)
        # Each nonnegative chunk sum is <=512*5M*(2**31-1)<2**63.
        # Convert each subtotal to a Python integer before summing chunks.
        total += int(_np.dot(values[start:stop],
                             _np.arange(start+1, stop+1, dtype=_np.int64)))
    return total % ((1 << 61) - 1)


def _hash_scan(seed, target, nonces):
    """Shared execution/calibration loop; four-byte ordering is big-endian."""
    clone = hashlib.sha256((str(seed) + ":").encode()).copy
    for nonce in nonces:
        digest = clone()
        digest.update(str(nonce).encode())
        if digest.digest()[:4] < target:
            return nonce
    return None


def hash_fast(params):
    """Return the first valid nonce, preserving the exact SHA-256 input."""
    seed, threshold = params["seed"], params["threshold"]
    if (type(seed) not in (str, int) or len(str(seed)) > 128
            or type(threshold) is not int or not 1 <= threshold <= 2**32):
        raise ValueError("Unsupported hash parameters")
    # Every four-byte digest is below 2**32; nonce zero necessarily wins.
    if threshold == 2**32:
        return 0
    return _hash_scan(seed, threshold.to_bytes(4, "big"), itertools.count())


def hash_success_probability(threshold, mean_seconds, available_seconds):
    """Geometric search model; throughput and available time are predictions."""
    if available_seconds <= 0 or mean_seconds <= 0:
        return 0.0
    probability = threshold / 2**32
    attempts = math.floor(available_seconds / (mean_seconds * probability))
    if attempts < 1:
        return 0.0
    if probability == 1:
        return 1.0
    return -math.expm1(attempts * math.log1p(-probability))


def matrix_parameters(params):
    n, mod, seed = (params[k] for k in ("n", "mod", "seed"))
    if (any(type(v) is not int for v in (n, mod, seed))
            or not 0 <= n <= 2048 or not 1 <= mod < 2**64
            or seed.bit_length() > 64):
        raise ValueError("Unsupported matrix parameters")
    return n, mod, seed


def matrix_checksum(params):
    """Sum(A B) = dot(column_sums(A), row_sums(B)), modulo m."""
    n, mod, seed = matrix_parameters(params)
    bits = random.Random(seed).getrandbits
    width = mod.bit_length()
    columns = [0] * n
    # Preserve every random draw and the reference's row-major draw order.
    for _ in range(n):
        for k in range(n):
            value = bits(width)
            while value >= mod:
                value = bits(width)
            columns[k] += value
    total = 0
    for k in range(n):
        row_sum = 0
        for _ in range(n):
            value = bits(width)
            while value >= mod:
                value = bits(width)
            row_sum += value
        total += columns[k] * row_sum
    return total % mod


def prime_parameters(params):
    lo, hi = params["lo"], params["hi"]
    if type(lo) is not int or type(hi) is not int:
        raise ValueError("Prime bounds must be integers")
    lo = max(lo, 2)
    if hi > 10**12 or hi - lo > 10_000_000:
        raise ValueError("Prime range exceeds resource bounds")
    return lo, hi


def prime_sieve(params):
    """Count primes in bounded segments, marking multiples of base primes."""
    lo, hi = prime_parameters(params)
    if hi <= lo:
        return 0
    limit = math.isqrt(hi - 1)
    base = bytearray(b"\x01") * (limit + 1)
    base[:2] = b"\x00\x00"
    for p in range(2, math.isqrt(limit) + 1):
        if base[p]:
            base[p*p:limit+1:p] = b"\x00" * ((limit-p*p)//p+1)
    primes = [p for p in range(2, limit+1) if base[p]]
    count = 0
    for start in range(lo, hi, 262144):
        stop = min(start+262144, hi)
        segment = bytearray(b"\x01") * (stop-start)
        for p in primes:
            first = max(p*p, ((start+p-1)//p)*p)
            if first < stop:
                segment[first-start:stop-start:p] = b"\x00" * ((stop-1-first)//p+1)
        count += segment.count(1)
    return count


class MyContractor(Contractor):
    """Exact fast executors with measured timing and independent bid feedback."""

    def __init__(self, *args, pricing="competitive", **kwargs):
        if pricing not in ("markup", "adaptive", "competitive"):
            raise ValueError("Unknown pricing policy")
        super().__init__(*args, **kwargs)
        self._pricing = pricing
        self._price_shares = {}
        self._price_wins = {}
        # Last run: hash work cost roughly twice its predicted billed interval.
        # These are pricing priors, not changes to honest runtime predictions.
        self._price_cost_ratios = {}
        self._fast = {}
        self._bias = {}
        self._overheads = deque(maxlen=20)
        self._network_seconds = 0.12  # Initial allowance; learn from settlements.
        self._quotes = {}
        self._awarded = set()
        self._measurements = deque(maxlen=128)
        self._timing_lock = threading.Lock()
        self._running = None
        self._draining = False
        self._stop_requested = None

    async def _main(self) -> None:
        # Python 3.9 requires constructing this queue on the running event loop.
        self._queue = asyncio.Queue()
        self._stop_requested = asyncio.Event()
        if self._auto_calibrate:
            self.calibrate_fast()
        runner = asyncio.create_task(super()._main())
        drainer = asyncio.create_task(self._drain(runner))
        loop = asyncio.get_running_loop()
        handlers = {}
        if self._auto_calibrate and threading.current_thread() is threading.main_thread():
            for sig in (signal.SIGINT, signal.SIGTERM):
                previous = signal.getsignal(sig)
                try:
                    loop.add_signal_handler(sig, self.request_stop)
                except (NotImplementedError, RuntimeError):
                    continue
                handlers[sig] = previous
        try:
            await runner
        except asyncio.CancelledError:
            if not self._draining:
                raise
        finally:
            drainer.cancel()
            for sig, previous in handlers.items():
                loop.remove_signal_handler(sig)
                signal.signal(sig, previous)

    def request_stop(self):
        self._draining = True
        self._log("stopping after outstanding bids and awarded work settle")
        if self._stop_requested is not None:
            self._stop_requested.set()

    async def _drain(self, runner):
        await self._stop_requested.wait()
        while self._commitments or self._running is not None:
            await asyncio.sleep(0.05)
        runner.cancel()

    async def _dispatch(self, message):
        if message.get("type") == "ERROR" and message.get("code") == "bidding_closed":
            task_id = message.get("task_id")
            if type(task_id) is not int:
                detail = message.get("message", "")
                match = re.fullmatch(r"task ([0-9]+) is not accepting proposals", detail) if isinstance(detail, str) else None
                task_id = int(match.group(1)) if match else None
            if task_id is not None and task_id not in self._awarded:
                self._commitments.pop(task_id, None)
                self._quotes.pop(task_id, None)
        if message.get("type") == "ACCEPT_PROPOSAL":
            task_id = message["task_id"]
            if task_id in self._awarded:
                return  # A replay must not enqueue the same work twice.
            if task_id in self._commitments:
                self._awarded.add(task_id)
        await super()._dispatch(message)
        if message.get("type") == "SETTLED":
            self._awarded.discard(message["task_id"])

    def on_registered(self):
        # Reconnection invalidates pending bids, but awarded work must survive.
        # The SDK replays currently open CFPs after calling this hook.
        for task_id in list(self._commitments):
            if task_id not in self._awarded:
                self._commitments.pop(task_id)
                self._quotes.pop(task_id, None)

    def calibrate_fast(self):
        """Measure our actual algorithms, before connecting or accepting work.

        Matrix coefficients use n squared, with small/large modulus buckets.
        The prime envelope covers base-prime generation/segment setup plus
        interval marking. Maxima across representative cases are conservative.
        """
        def measure(fn, params, repeats=3):
            times = []
            for _ in range(repeats):
                started = time.perf_counter()
                fn(params)
                times.append(time.perf_counter() - started)
            return statistics.median(times)

        fast = {}
        # Fixed work measures throughput without search luck. Include a long
        # UTF-8 seed; the prefix is hashed once, not on each attempt.
        fast["hash"] = max(measure(
            lambda p: _hash_scan(p["seed"], b"\0\0\0\0", itertools.islice(itertools.count(), 150_000)),
            {"seed": seed}) / 150_000 for seed in (370, "é" * 128))
        for bucket, mods in ((32, (1000003, 2**20)), (64, (2**63-1, 2**63))):
            coefficients = [measure(matrix_checksum, {"n": n, "mod": mod, "seed": 370}) / n**2
                            for n in (96, 192) for mod in mods]
            fast["matrix" + str(bucket)] = max(coefficients)
        setup = []
        for hi in (2_000_000, 100_000_000, 10**12):
            elapsed = measure(prime_sieve, {"lo": hi-1, "hi": hi})
            setup.append(elapsed / (2 * math.isqrt(hi-1)))
        fast["prime_setup"] = max(setup)
        marking = []
        for lo, width in ((2_000_000, 262144), (10_000_000, 786432), (10**9, 262144)):
            elapsed = measure(prime_sieve, {"lo": lo, "hi": lo+width})
            marking.append(elapsed / width)
        fast["prime_marking"] = max(marking)
        fast["sort"] = max(measure(sort_fast, {"seed": 370, "n": n}) /
                           (n * math.log2(n)) for n in (100_000, 400_000, 1_200_000))
        fast["monte"] = max(measure(monte_carlo_fast, {"seed": 370, "samples": n}) / n
                            for n in (100_000, 500_000))
        self._fast = fast
        self._log("fast calibration complete (matrix n²; prime sieve; exact fast sort)")
        self._log("Monte Carlo backend: " + ("NumPy float64 batches" if _np is not None
                                            else "Python fallback (NumPy unavailable)"))

    def _base_estimate(self, task):
        if task.task_type == "hash_search" and "hash" in self._fast:
            return 0.0005 + (2**32 / task.params["threshold"]) * self._fast["hash"]
        if task.task_type == "monte_carlo_pi" and "monte" in self._fast:
            return 0.0005 + task.params["samples"] * self._fast["monte"]
        if task.task_type == "sort_checksum":
            n = task.params["n"]
            coefficient = self._fast.get("sort")
            return (0.0005 + n * math.log2(max(n, 2)) * coefficient
                    if coefficient is not None else float("inf"))
        if task.task_type == "matmul_mod":
            n, mod, _ = matrix_parameters(task.params)
            coefficient = self._fast.get("matrix32" if mod.bit_length() <= 32 else "matrix64")
            return 0.0005 + n*n*coefficient if coefficient is not None else float("inf")
        if task.task_type == "prime_count":
            lo, hi = prime_parameters(task.params)
            if not self._fast:
                return float("inf")
            if hi <= lo:
                return 0.0005
            width = hi-lo
            segments = (width+262143)//262144
            setup = self._fast["prime_setup"] * math.isqrt(hi-1) * (1+segments)
            marking = self._fast["prime_marking"] * width
            return 0.0005 + setup + marking
        return super().estimate(task)

    def estimate(self, task):
        return self._base_estimate(task) * self._bias.get(task.task_type, 1.0)

    @property
    def quoted_overhead(self):
        """Predict delivery overhead from prior observations, with a margin."""
        if self._pricing != "competitive":
            return self._network_seconds
        if not self._overheads:
            return min(self._network_seconds, 0.065)
        return min(self._network_seconds, max(0.05, statistics.mean(self._overheads) + 0.02))

    @property
    def queue_seconds(self):
        now = time.perf_counter()
        with self._timing_lock:
            running = self._running
        if running is not None:
            task_id, started, predicted = running
            remaining = predicted - (now - started)
            # Once current work overruns its estimate, don't promise new jobs
            # based on the SDK's clamped-to-zero remaining time.
            if remaining <= 0:
                return float("inf")
        total = 0.0
        for task_id, commitment in self._commitments.items():
            quote = self._quotes.get(task_id)
            # A delivery quote contains the queue that preceded it. Reserve
            # only this job's compute + overhead, not that earlier queue again.
            seconds = (quote["compute"] + quote["overhead"] if quote is not None
                       else commitment.est_seconds)
            if running is not None and task_id == running[0]:
                seconds = remaining + (quote["overhead"] if quote is not None else 0)
            elif commitment.started_at is not None:
                seconds = max(0.0, seconds - (now - commitment.started_at))
            total += seconds
        if running is not None:
            task_id = running[0]
            if task_id not in self._commitments:
                total += remaining  # Timed-out work may still be computing.
        return total

    def _supported(self, task):
        p = task.params
        if task.task_type == "matmul_mod":
            matrix_parameters(p)
        elif task.task_type == "prime_count":
            prime_parameters(p)
        elif task.task_type in ("monte_carlo_pi", "sort_checksum"):
            key, maximum = ("samples", 50_000_000) if task.task_type == "monte_carlo_pi" else ("n", 5_000_000)
            if (type(p[key]) is not int or not 0 <= p[key] <= maximum
                    or type(p["seed"]) is not int or p["seed"].bit_length() > 64):
                return False
        elif task.task_type == "hash_search":
            if (type(p["threshold"]) is not int or not 1 <= p["threshold"] <= 2**32
                    or type(p["seed"]) not in (str, int) or len(str(p["seed"])) > 128):
                return False
        else:
            return False
        return True

    def on_cfp(self, task: Task) -> Bid | None:
        if self._draining:
            return None
        try:
            if not self._supported(task):
                return None
            if any(not math.isfinite(v) or v <= 0 for v in (task.budget, task.deadline_s)):
                return None
            if not math.isfinite(self.rules.cost_rate) or self.rules.cost_rate < 0:
                return None
            compute = self.estimate(task)
            queue = self.queue_seconds
            safe_finish = queue + compute + self._network_seconds
            if not math.isfinite(safe_finish) or safe_finish > task.deadline_s:
                return None
            # Match wire precision without rounding a promise down or sending
            # a bid that becomes invalid only after SDK serialization.
            safe_finish = math.ceil(safe_finish * 10000) / 10000
            if safe_finish > task.deadline_s:
                return None
            finish = math.ceil((queue + compute + self.quoted_overhead) * 10000) / 10000
            # Track the estimated cost even when bidding below it. Competitive
            # pricing prioritizes winning work; it does not enforce a cost floor.
            success = 1.0
            cost_seconds = (finish if self._pricing == "competitive"
                            and task.task_type != "hash_search" else safe_finish)
            expected_cost = cost_seconds * self.rules.cost_rate
            if self._pricing == "competitive" and task.task_type == "hash_search":
                if (not math.isfinite(self.rules.penalty_rate) or self.rules.penalty_rate < 0
                        or not math.isfinite(self.rules.late_credit)
                        or not 0 <= self.rules.late_credit <= 1):
                    return None
                success = hash_success_probability(task.params["threshold"], compute,
                    task.deadline_s - queue - self._network_seconds)
                if success < 0.95:
                    return None  # Bound modelled per-contract deadline risk.
                expected_cost += (1-success) * self.rules.penalty_rate * task.budget
                # A timeout need not earn late credit, so count payment only
                # on on-time success. This is conservative when late_credit > 0.
                expected_cost /= success
            price = round(expected_cost * 1.28, 4)
            if not math.isfinite(price):
                return None
            floor = price
            share = self._price_shares.get(task.task_type,
                0.01 if self._pricing == "competitive" else 0.5)
            if self._pricing == "competitive":
                ceiling = math.floor(task.budget * 10000) / 10000
                if ceiling < 0.01:
                    return None
                ratio = self._price_cost_ratios.get(task.task_type,
                    2.1 if task.task_type == "hash_search" else 0.9)
                target = expected_cost * ratio
                # Stop buying expensive hash searches for almost no revenue.
                # Predictable work may still bid below cost to stay competitive.
                if task.task_type == "hash_search" and target > ceiling:
                    return None
                price = min(ceiling, max(0.01, round(target, 4), round(share * ceiling, 4)))
            elif price > task.budget:
                return None
            elif self._pricing == "adaptive":
                # Explore the available budget without bidding below the
                # baseline minimum. Floor the budget to valid wire precision.
                ceiling = math.floor(task.budget * 10000) / 10000
                if floor > ceiling:
                    return None
                price = min(ceiling, round(floor + share * (ceiling-floor), 4))
        except (KeyError, TypeError, ValueError, OverflowError):
            return None
        self._quotes[task.task_id] = {"task_type": task.task_type, "compute": compute,
            "queue": queue, "overhead": self._network_seconds, "estimate": finish,
            "quoted_overhead": self.quoted_overhead, "safe_finish": safe_finish,
            "price": price, "budget": task.budget, "pricing": self._pricing,
            "baseline_price": floor, "price_share": share if self._pricing != "markup" else 0,
            "expected_cost": expected_cost,
            "model_success_probability": (success if self._pricing == "competitive"
                and task.task_type == "hash_search" else None)}
        self._log("BID " + json.dumps({"task_id": task.task_id, **self._quotes[task.task_id]}))
        return Bid(price=price, est_seconds=finish)

    def execute(self, task: Task) -> int:
        # verify.py constructs the executor via __new__, so pure computation
        # must also work without networking/calibration/observation state.
        tracking = hasattr(self, "_timing_lock")
        if tracking:
            predicted = self.estimate(task)
            base_estimate = self._base_estimate(task)
            started = time.perf_counter()
            with self._timing_lock:
                self._running = (task.task_id, started, predicted)
        try:
            if task.task_type == "matmul_mod":
                result = matrix_checksum(task.params)
            elif task.task_type == "prime_count":
                result = prime_sieve(task.params)
            elif task.task_type == "sort_checksum":
                result = sort_fast(task.params)
            elif task.task_type == "monte_carlo_pi":
                result = monte_carlo_fast(task.params)
            elif task.task_type == "hash_search":
                result = hash_fast(task.params)
            else:
                result = super().execute(task)
            if tracking:
                duration = time.perf_counter() - started
                with self._timing_lock:
                    self._measurements.append((task.task_id, duration, base_estimate))
            return result
        finally:
            if tracking:
                with self._timing_lock:
                    self._running = None

    def on_reject(self, task_id, winner, price):
        quote = self._quotes.pop(task_id, None)
        if (quote and self._pricing in ("adaptive", "competitive") and winner
                and winner != self.name and type(price) in (int, float)
                and math.isfinite(price) and price >= 0):
            kind = quote["task_type"]
            if self._pricing == "competitive":
                self._price_shares[kind] = self._price_shares.get(kind, 0.01) * 0.25
                old = self._price_cost_ratios.get(kind, 2.1 if kind == "hash_search" else 0.9)
                self._price_cost_ratios[kind] = max(1.05 if kind == "hash_search" else 0.8, old * 0.85)
                self._price_wins[kind] = 0
            else:
                self._price_shares[kind] = max(0.0, self._price_shares.get(kind, 0.5) - 0.10)

    def on_bid_invalid(self, task_id, reason):
        self._quotes.pop(task_id, None)

    def on_settled(self, settlement):
        quote = self._quotes.pop(settlement.task_id, None)
        if quote and self._pricing == "competitive":
            kind = quote["task_type"]
            # A completed loss is evidence to raise the next price, not a win
            # that justifies continuing to sell work for near-zero revenue.
            billed = settlement.cost + settlement.penalty
            expected = quote.get("expected_cost", 0)
            if (math.isfinite(settlement.profit) and settlement.profit < 0
                    and math.isfinite(billed) and billed >= 0
                    and math.isfinite(expected) and expected > 0):
                old = self._price_cost_ratios.get(kind, 2.1 if kind == "hash_search" else 0.9)
                self._price_cost_ratios[kind] = max(old, min(10.0, 1.05 * billed / expected))
            self._price_wins[kind] = (self._price_wins.get(kind, 0) + 1
                if settlement.verdict == "correct" else 0)
            if self._price_wins[kind] >= 2:
                # Add at least one cent at this budget: multiplying a tiny
                # share alone leaves its rounded bid unchanged indefinitely.
                self._price_shares[kind] = min(0.95,
                    max(self._price_shares.get(kind, 0.01) * 1.10,
                        (quote["price"] + 0.01) / quote["budget"]))
                self._price_wins[kind] = 0
        if quote and self._pricing == "adaptive" and settlement.verdict == "correct":
            kind = quote["task_type"]
            self._price_shares[kind] = min(0.95, self._price_shares.get(kind, 0.5) + 0.05)
        with self._timing_lock:
            measurement = next((v for v in reversed(self._measurements)
                                if v[0] == settlement.task_id), None)
            self._measurements = deque((v for v in self._measurements
                if v[0] != settlement.task_id), maxlen=128)
        if quote and measurement and settlement.verdict == "correct":
            _, duration, base = measurement
            if math.isfinite(base) and base > 0 and settlement.task_type != "hash_search":
                old = self._bias.get(settlement.task_type, 1.0)
                # Compare compute time with the raw model, not an already
                # corrected quote. Hash variance must not distort throughput.
                ratio = min(4.0, max(0.5, duration/base))
                self._bias[settlement.task_type] = old*0.8 + ratio*0.2
            if (quote["queue"] == 0 and settlement.runtime is not None
                    and math.isfinite(settlement.runtime) and math.isfinite(duration)
                    and 0 <= duration <= settlement.runtime):
                self._overheads.append(settlement.runtime-duration)
                if len(self._overheads) >= 3:
                    ordered = sorted(self._overheads)
                    self._network_seconds = max(0.05,
                        ordered[math.ceil(0.9*len(ordered))-1] + 0.02,
                        statistics.mean(ordered) + 0.02)
        self._log("MEASUREMENT " + json.dumps({"task_id": settlement.task_id,
            "task_type": settlement.task_type, "verdict": settlement.verdict,
            "runtime": settlement.runtime, "estimate": settlement.est_seconds,
            "compute_seconds": measurement[1] if measurement else None,
            "revenue": settlement.revenue, "cost": settlement.cost,
            "penalty": settlement.penalty, "profit": settlement.profit,
            "delivery_allowance": self._network_seconds,
            "quoted_overhead": self.quoted_overhead}))


def env_value(key_name) -> str | None:
    """Read a setting from the environment, then the .env beside this file.

    The local file supports plain or quoted KEY=value lines and full-line
    comments. Values are literal: no shell commands or variable expansion.
    """
    if key_name in os.environ:
        return os.environ[key_name] or None
    try:
        lines = Path(__file__).with_name(".env").read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        return None
    for line in lines:
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        key, separator, value = line.partition("=")
        if key.strip() != key_name:
            continue
        if not separator:
            raise ValueError("Setting in .env must use KEY=value format")
        value = value.strip()
        if value.startswith(("'", '"')):
            if len(value) < 2 or value[-1] != value[0]:
                raise ValueError("Setting in .env has unmatched quotes")
            value = value[1:-1]
        return value or None
    return None


def class_token() -> str | None:
    return env_value("CLASS_TOKEN")


def main() -> None:
    parser = argparse.ArgumentParser(description="CPSC 370 Contract Net contractor")
    parser.add_argument("--name", required=True, help="your team name, e.g. Team_07")
    destination = parser.add_mutually_exclusive_group()
    destination.add_argument("--url", help="explicit WebSocket URL; overrides the configured tournament URL")
    destination.add_argument("--practice", action="store_true", help="join the course practice room")
    parser.add_argument("--token", default=None, help="override CLASS_TOKEN from the environment or .env")
    parser.add_argument("--pricing", choices=("markup", "adaptive", "competitive"), default="competitive",
                        help="competitive pricing with hash risk checks (default), or legacy comparison modes")
    args = parser.parse_args()

    try:
        token = args.token if args.token is not None else class_token()
        url = (args.url if args.url is not None else
               "wss://contractnet.blackdial.workers.dev/agent?room=practice" if args.practice else
               env_value("INSTRUCTOR_TOURNAMENT_WEBSOCKET_URL"))
    except (OSError, UnicodeError, ValueError):
        parser.error("Could not load configuration; check the local .env file format and permissions.")
    if not url:
        parser.error("Set INSTRUCTOR_TOURNAMENT_WEBSOCKET_URL, provide --url, or use --practice.")
    if not url.startswith(("wss://", "ws://")):
        parser.error("The destination must be a ws:// or wss:// WebSocket URL.")

    MyContractor(
        name=args.name,
        url=url,
        token=token,
        pricing=args.pricing,
    ).run()


if __name__ == "__main__":
    main()
