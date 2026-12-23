"""Builds the per-file inner graph from the node functions in file_nodes.py.

Compiled once per worker process (in worker.init_worker) and invoked once per
file assigned to that worker.
"""

from langgraph.graph import END, StateGraph

import file_nodes as nodes
from file_state import FileState


def build_file_graph():
    graph = StateGraph(FileState)
    graph.add_node("extract", nodes.node_extract)
    graph.add_node("classify", nodes.node_classify)
    graph.add_node("build_result", nodes.node_build_result)
    graph.add_node("write", nodes.node_write)

    graph.set_entry_point("extract")
    graph.add_edge("extract", "classify")
    graph.add_edge("classify", "build_result")
    graph.add_edge("build_result", "write")
    graph.add_edge("write", END)
    # No checkpointer needed: this graph is invoked synchronously once per
    # file, entirely within one worker process's lifetime - there's no
    # cross-process or cross-restart persistence requirement for a single
    # file's own steps.
    return graph.compile()
