import type { GraphNode, TransactionGraph } from "@/types";

/** Text equivalents for the network drawing, so the finding does not depend on seeing it. */

const labels = (graph: TransactionGraph) => new Map(graph.nodes.map((node) => [node.id, node.label]));

export function sharedDevices(graph: TransactionGraph): Array<{ device: string; users: string[] }> {
    const name = labels(graph);
    const users = new Map<string, string[]>();
    for (const edge of graph.edges) {
        if (edge.type !== "USED_DEVICE") continue;
        users.set(edge.target, [...(users.get(edge.target) ?? []), name.get(edge.source) ?? edge.source]);
    }
    return [...users]
        .filter(([, list]) => list.length > 1)
        .map(([device, list]) => ({ device: name.get(device) ?? device, users: list }));
}

export function summariseGraph(graph: TransactionGraph): string {
    const count = (type: GraphNode["type"], noun: string) => {
        const total = graph.nodes.filter((node) => node.type === type).length;
        return total === 0 ? [] : [`${total} ${noun}${total === 1 ? "" : "s"}`];
    };
    const parts = [...count("USER", "user"), ...count("MERCHANT", "merchant"), ...count("DEVICE", "device")];
    const listed = parts.length > 1 ? `${parts.slice(0, -1).join(", ")} and ${parts.at(-1)}` : parts.join("");
    const shared = sharedDevices(graph).map(({ device, users }) => `${users.length} users share device ${device}.`);
    return `${listed}. ${shared.length > 0 ? shared.join(" ") : "No shared devices."}`;
}

export function connections(graph: TransactionGraph) {
    const name = labels(graph);
    return graph.edges.map((edge) => ({
        from: name.get(edge.source) ?? edge.source,
        relation: edge.type.toLowerCase().replaceAll("_", " "),
        to: name.get(edge.target) ?? edge.target,
        amount: edge.amount,
    }));
}
