"use client";

import { memo, useEffect, useRef } from "react";
import * as d3 from "d3";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { PanelEmpty, PanelError, PanelLoading, StaleNotice } from "@/components/ui/panel-status";
import { connections, summariseGraph } from "@/lib/graph-summary";
import type { PanelState } from "@/lib/panel-state";
import { formatPercent } from "@/lib/utils";
import type { GraphNode, TransactionGraph } from "@/types";

type SimulationNode = GraphNode & d3.SimulationNodeDatum;
type SimulationLink = d3.SimulationLinkDatum<SimulationNode>;

const WIDTH = 800;
const HEIGHT = 400;
const FLAGGED = "#f87171";
const CLEAR = "#d4d4d8";
const LINK = "#71717a";
const LABEL = "#d4d4d8";

// Shape carries the node type and colour carries risk, so neither depends on colour alone.
const SHAPE: Record<GraphNode["type"], d3.SymbolType> = {
    USER: d3.symbolCircle,
    MERCHANT: d3.symbolSquare,
    DEVICE: d3.symbolTriangle,
};
const symbol = (type: GraphNode["type"], size: number) => d3.symbol(SHAPE[type] ?? d3.symbolCircle, size)() ?? "";
const end = (point: SimulationLink["source"]) => (typeof point === "object" ? point : { x: 0, y: 0 });

function drawGraph(svgElement: SVGSVGElement, graph: TransactionGraph, reduceMotion: boolean) {
    const svg = d3.select(svgElement);
    svg.selectAll("*").remove();

    // D3 mutates coordinates and link endpoints, so never hand it cached query data.
    const nodes: SimulationNode[] = graph.nodes.map((node) => ({ ...node }));
    const links: SimulationLink[] = graph.edges.map(({ source, target }) => ({ source, target }));

    const simulation = d3.forceSimulation(nodes)
        .force("link", d3.forceLink<SimulationNode, SimulationLink>(links).id((node) => node.id).distance(120))
        .force("charge", d3.forceManyBody().strength(-700))
        .force("center", d3.forceCenter(WIDTH / 2, HEIGHT / 2))
        .force("y", d3.forceY(HEIGHT / 2).strength(0.12))
        .force("collision", d3.forceCollide(34));

    const container = svg.append("g");
    const link = container.append("g").selectAll("line").data(links).join("line")
        .attr("stroke", LINK).attr("stroke-width", 1.5);
    const node = container.append("g").selectAll("path").data(nodes).join("path")
        .attr("d", (item) => symbol(item.type, 260))
        .attr("fill", (item) => (item.isFlagged ? FLAGGED : CLEAR))
        .attr("stroke", "#09090b").attr("stroke-width", 2);
    node.append("title").text((item) => `${item.label}, ${item.type.toLowerCase()}, highest score ${formatPercent(item.riskScore, 0)}`);
    const label = container.append("g").selectAll("text").data(nodes).join("text")
        .text((item) => item.label.replace(/^syn-/, ""))
        .attr("font-size", 12).attr("fill", LABEL).attr("dx", 14).attr("dy", 4);

    const place = () => {
        for (const item of nodes) {
            item.x = Math.max(16, Math.min(WIDTH - 150, item.x ?? 0));
            item.y = Math.max(16, Math.min(HEIGHT - 16, item.y ?? 0));
        }
        link.attr("x1", (item) => end(item.source).x ?? 0).attr("y1", (item) => end(item.source).y ?? 0)
            .attr("x2", (item) => end(item.target).x ?? 0).attr("y2", (item) => end(item.target).y ?? 0);
        node.attr("transform", (item) => `translate(${item.x},${item.y})`);
        label.attr("x", (item) => item.x ?? 0).attr("y", (item) => item.y ?? 0);
    };

    if (reduceMotion) {
        simulation.stop().tick(300);
        place();
    } else {
        simulation.on("tick", place);
    }
    return () => { simulation.stop(); };
}

const GraphDrawing = memo(function GraphDrawing({ graph }: { graph: TransactionGraph }) {
    const svgRef = useRef<SVGSVGElement>(null);

    useEffect(() => {
        if (!svgRef.current) return;
        return drawGraph(svgRef.current, graph, window.matchMedia("(prefers-reduced-motion: reduce)").matches);
    }, [graph]);

    return (
        <svg ref={svgRef} role="img" aria-label={summariseGraph(graph)} viewBox={`0 0 ${WIDTH} ${HEIGHT}`} className="w-full" />
    );
});

function LegendMark({ type, flagged = false }: { type: GraphNode["type"]; flagged?: boolean }) {
    return (
        <svg aria-hidden="true" viewBox="-10 -10 20 20" className="h-4 w-4">
            <path d={symbol(type, 150)} fill={flagged ? FLAGGED : CLEAR} />
        </svg>
    );
}

export function NetworkGraph({ state, userId }: { state: PanelState<TransactionGraph>; userId?: string | null }) {
    return (
        <Card>
            <CardHeader className="pb-3">
                <CardTitle>Who else is connected</CardTitle>
                {state.kind === "ready" && <p className="text-sm text-zinc-300">{summariseGraph(state.data)}</p>}
            </CardHeader>
            <CardContent>
                {state.kind === "loading" && <PanelLoading label="Loading connections" rows={5} />}
                {state.kind === "error" && <PanelError failure={state.failure} />}
                {state.kind === "empty" && (
                    <PanelEmpty title="No connections">{userId ?? "This user"} has no transactions in the graph.</PanelEmpty>
                )}
                {state.kind === "ready" && (
                    <>
                        <StaleNotice stale={state.stale} />
                        <div className="rounded-xl border border-zinc-800 bg-zinc-950 p-3">
                            <GraphDrawing graph={state.data} />
                        </div>
                        <ul className="mt-4 flex flex-wrap gap-x-5 gap-y-2 text-xs text-zinc-300">
                            <li className="flex items-center gap-1.5"><LegendMark type="USER" /> User</li>
                            <li className="flex items-center gap-1.5"><LegendMark type="MERCHANT" /> Merchant</li>
                            <li className="flex items-center gap-1.5"><LegendMark type="DEVICE" /> Device</li>
                            <li className="flex items-center gap-1.5"><LegendMark type="USER" flagged /> Red: has a transaction scored 70% or higher</li>
                        </ul>
                        <details className="mt-4 text-sm">
                            <summary className="cursor-pointer rounded py-1 text-zinc-100">Show connections as a table</summary>
                            <div className="mt-2 overflow-x-auto" tabIndex={0} role="region" aria-label="Connections table">
                                <table className="w-full text-left text-xs">
                                    <thead className="text-zinc-400">
                                        <tr>
                                            <th scope="col" className="py-2 pr-4 font-medium">From</th>
                                            <th scope="col" className="py-2 pr-4 font-medium">Link</th>
                                            <th scope="col" className="py-2 pr-4 font-medium">To</th>
                                        </tr>
                                    </thead>
                                    <tbody className="text-zinc-200">
                                        {connections(state.data).map(({ from, relation, to }) => (
                                            <tr key={`${from} ${relation} ${to}`} className="border-t border-zinc-800">
                                                <td className="py-2 pr-4">{from}</td>
                                                <td className="py-2 pr-4">{relation}</td>
                                                <td className="py-2 pr-4">{to}</td>
                                            </tr>
                                        ))}
                                    </tbody>
                                </table>
                            </div>
                        </details>
                    </>
                )}
            </CardContent>
        </Card>
    );
}
