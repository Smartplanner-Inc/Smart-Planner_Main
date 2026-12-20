"""Prerequisite-graph helpers: DAG validation, cycle breaking, topo order.

Edges are ``(task, depends_on)`` pairs meaning *depends_on must finish before
task starts*.
"""

from collections import defaultdict


class CycleError(ValueError):
    def __init__(self, cycle):
        self.cycle = list(cycle)
        super().__init__("Circular dependency: " + " -> ".join(str(n) for n in self.cycle))


def _adjacency(nodes, edges):
    graph = defaultdict(list)  # prerequisite -> dependents
    for task, dep in edges:
        graph[dep].append(task)
    for node in nodes:
        graph.setdefault(node, [])
    return graph


def find_cycle(nodes, edges):
    """Return one cycle as a node list (first node repeated at the end) or None."""
    graph = _adjacency(nodes, edges)
    WHITE, GREY, BLACK = 0, 1, 2
    color = {n: WHITE for n in graph}
    parent = {}

    for root in sorted(graph, key=str):
        if color[root] != WHITE:
            continue
        stack = [(root, iter(sorted(graph[root], key=str)))]
        color[root] = GREY
        while stack:
            node, children = stack[-1]
            advanced = False
            for child in children:
                if color.get(child, WHITE) == WHITE:
                    color[child] = GREY
                    parent[child] = node
                    stack.append((child, iter(sorted(graph[child], key=str))))
                    advanced = True
                    break
                if color.get(child) == GREY:
                    cycle = [child]
                    cur = node
                    while cur != child:
                        cycle.append(cur)
                        cur = parent[cur]
                    cycle.append(child)
                    cycle.reverse()
                    return cycle
            if not advanced:
                color[node] = BLACK
                stack.pop()
    return None


def validate_dag(nodes, edges):
    """Return a topological order (prerequisites first) or raise CycleError.

    Raises ValueError for edges that reference unknown nodes or self-loops.
    """
    node_set = set(nodes)
    for task, dep in edges:
        if task == dep:
            raise CycleError([task, task])
        if task not in node_set or dep not in node_set:
            raise ValueError(f"Edge references unknown node: {task!r} -> {dep!r}")

    cycle = find_cycle(node_set, edges)
    if cycle:
        raise CycleError(cycle)

    indegree = {n: 0 for n in node_set}
    graph = _adjacency(node_set, edges)
    for task, _dep in edges:
        indegree[task] += 1
    ready = sorted((n for n, d in indegree.items() if d == 0), key=str)
    order = []
    while ready:
        node = ready.pop(0)
        order.append(node)
        for nxt in sorted(graph[node], key=str):
            indegree[nxt] -= 1
            if indegree[nxt] == 0:
                ready.append(nxt)
        ready.sort(key=str)
    return order


def break_cycles(nodes, edges):
    """Drop the minimum edges needed (one per detected cycle) to get a DAG.

    Returns ``(kept_edges, dropped)`` where ``dropped`` is a list of
    ``{"edge": (task, dep), "cycle": [...]}`` explanations. Unknown-node edges
    and self-loops are dropped too.
    """
    node_set = set(nodes)
    kept, dropped = [], []
    seen = set()
    for task, dep in edges:
        if (task, dep) in seen:
            continue
        seen.add((task, dep))
        if task == dep:
            dropped.append({"edge": (task, dep), "cycle": [task, task], "reason": "self_loop"})
        elif task not in node_set or dep not in node_set:
            dropped.append({"edge": (task, dep), "cycle": [], "reason": "unknown_reference"})
        else:
            kept.append((task, dep))

    while True:
        cycle = find_cycle(node_set, kept)
        if not cycle:
            break
        # cycle is in dependency-flow order: a -> b means b depends on a.
        # Drop the edge closing the cycle (last hop).
        closing_dep, closing_task = cycle[-2], cycle[-1]
        edge = (closing_task, closing_dep)
        kept.remove(edge)
        dropped.append({"edge": edge, "cycle": cycle, "reason": "cycle"})
    return kept, dropped
