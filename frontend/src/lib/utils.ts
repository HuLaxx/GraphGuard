import { type ClassValue, clsx } from "clsx";
import { twMerge } from "tailwind-merge";

export function cn(...inputs: ClassValue[]) {
    return twMerge(clsx(inputs));
}

/** Never assumes a currency: an amount without one is shown as a bare number. */
export function formatCurrency(amount: number | null, currency: string | null): string {
    if (amount === null) return "Unknown";
    if (!currency || !/^[A-Za-z]{3}$/.test(currency)) return `${amount.toFixed(2)} (currency unknown)`;
    return new Intl.NumberFormat("en-GB", { style: "currency", currency }).format(amount);
}

export function formatNumber(value: number): string {
    if (value >= 1000000) return `${(value / 1000000).toFixed(1)}M`;
    if (value >= 1000) return `${(value / 1000).toFixed(1)}K`;
    return value.toString();
}

export function formatPercent(value: number, decimals: number = 1): string {
    return `${(value * 100).toFixed(decimals)}%`;
}

export function formatDate(date: string | null): string {
    const parsed = date === null ? NaN : Date.parse(date);
    if (Number.isNaN(parsed)) return "Unknown";
    return new Intl.DateTimeFormat("en-GB", {
        day: "numeric",
        month: "short",
        hour: "2-digit",
        minute: "2-digit",
    }).format(parsed);
}

export function formatStatus(status: string): string {
    const words = status.toLowerCase().replaceAll("_", " ");
    return words.charAt(0).toUpperCase() + words.slice(1);
}

export function getPriorityColor(priority: string): string {
    const colors: Record<string, string> = {
        CRITICAL: "bg-red-700 text-white",
        HIGH: "bg-red-500/15 text-red-300 border-red-500/40",
        MEDIUM: "bg-amber-500/15 text-amber-300 border-amber-500/40",
    };
    return colors[priority] || "bg-zinc-700 text-zinc-100";
}
