"""Offline checks for the September 10 competition-first pricing change."""
import math
from prove_optimizations import make_agent, task_for, protocol_checks, lifecycle_checks
from contractnet import Settlement


def pricing_checks():
    agent = make_agent('Check', '', auto_calibrate=False, verbose=False, pricing='competitive')
    agent.rates = {'monte_carlo_pi': 100, 'hash_search': 2**32 / 10000}
    task = task_for('monte_carlo_pi', {'samples': 100, 'seed': 1}, budget=10)
    bid = agent.on_cfp(task)
    assert bid is not None and 0 < bid.price < bid.est_seconds
    assert bid.est_seconds == 1.065
    agent.on_reject(1, 'Peer', .1)
    assert agent.on_cfp(task).price < bid.price
    before = agent.on_cfp(task).price
    agent.on_settled(Settlement(1, task.task_type, 'correct', before, 2, 0, before-2, 2, 1))
    assert agent.on_cfp(task).price >= 2.1
    # Repeated losses cannot drive revenue back to a rounded zero.
    for _ in range(100):
        agent.on_cfp(task); agent.on_reject(1, 'Peer', 0)
    assert agent.on_cfp(task).price >= .8 * 1.065 - .0001
    assert 'hash_search' not in agent._price_shares
    # Two profitable deliveries raise by at least a cent at this budget.
    for _ in range(2):
        prior = agent.on_cfp(task).price
        agent.on_settled(Settlement(1, task.task_type, 'correct', prior, .1, 0, prior-.1, .1, 1))
    assert agent.on_cfp(task).price >= prior + .0099
    h = lambda deadline, budget=10: task_for('hash_search', {'seed':370,'threshold':10000}, deadline=deadline,budget=budget)
    assert agent.on_cfp(h(2)) is None
    hb = agent.on_cfp(h(3.2))
    assert hb is not None and hb.price > 2
    assert agent.on_cfp(h(3.2,.5)) is None
    assert agent.on_cfp(task_for('monte_carlo_pi', {'samples':100,'seed':1},deadline=.1)) is None
    assert agent.on_cfp(task_for('monte_carlo_pi', {'samples':100,'seed':1},budget=.001)) is None
    agent.request_stop(); assert agent.on_cfp(task) is None
    print('PASS: measured-cost recovery, below-cost admission, bounded loss feedback, nonzero revenue, meaningful increases, hash risk, deadline guards.')


def main():
    pricing_checks()
    lifecycle_checks()
    protocol_checks('competitive')
    print('PASS: below-cost bids, live feedback, minimum-price/budget bounds, hash/deadline checks, lifecycle, and all-five-task localhost integration.')


if __name__ == '__main__':
    main()
