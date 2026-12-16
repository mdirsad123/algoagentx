"use client";

import { Bar, BarChart, CartesianGrid, Cell, Line, LineChart, ReferenceLine, ResponsiveContainer, Tooltip, XAxis, YAxis } from "recharts";
import type { AccountStatistics } from "@/lib/api/broker-analytics";
import { formatAmount } from "./broker-utils";

const axis = { stroke: "rgba(255,255,255,0.35)", fontSize: 11 };
const tooltipStyle = { background: "#141a33", border: "1px solid rgba(255,255,255,0.12)", borderRadius: 12, color: "#fff", fontSize: 12 };

/** D. Cumulative P&L line and daily P&L bars (closed trades, after fees). */
export function AccountCharts({ stats, currency }: { stats: AccountStatistics; currency: string }) {
  const data = stats.charts.daily.map((d) => ({ ...d, pnl: Number(d.pnl), cumulative: Number(d.cumulative), label: d.date.slice(5) }));
  if (!data.length) return null;
  const fmt = (value: number) => formatAmount(value, currency, true);
  return (
    <div className="grid grid-cols-1 gap-4 lg:grid-cols-2">
      <div className="rounded-2xl border border-white/10 bg-white/[0.04] p-4">
        <h3 className="mb-3 text-sm font-semibold text-white">Cumulative P&amp;L</h3>
        <div className="h-60">
          <ResponsiveContainer width="100%" height="100%">
            <LineChart data={data} margin={{ top: 5, right: 10, left: 0, bottom: 0 }}>
              <CartesianGrid stroke="rgba(255,255,255,0.06)" vertical={false} />
              <XAxis dataKey="label" tick={axis} tickLine={false} axisLine={false} minTickGap={16} />
              <YAxis tick={axis} tickLine={false} axisLine={false} width={56} />
              <ReferenceLine y={0} stroke="rgba(255,255,255,0.25)" />
              <Tooltip contentStyle={tooltipStyle} formatter={(value: number) => [fmt(value), "Cumulative"]} labelFormatter={(_l, payload) => payload?.[0]?.payload?.date || ""} />
              <Line type="monotone" dataKey="cumulative" stroke="hsl(var(--primary))" strokeWidth={2.5} dot={false} />
            </LineChart>
          </ResponsiveContainer>
        </div>
      </div>
      <div className="rounded-2xl border border-white/10 bg-white/[0.04] p-4">
        <h3 className="mb-3 text-sm font-semibold text-white">Daily P&amp;L</h3>
        <div className="h-60">
          <ResponsiveContainer width="100%" height="100%">
            <BarChart data={data} margin={{ top: 5, right: 10, left: 0, bottom: 0 }}>
              <CartesianGrid stroke="rgba(255,255,255,0.06)" vertical={false} />
              <XAxis dataKey="label" tick={axis} tickLine={false} axisLine={false} minTickGap={16} />
              <YAxis tick={axis} tickLine={false} axisLine={false} width={56} />
              <ReferenceLine y={0} stroke="rgba(255,255,255,0.25)" />
              <Tooltip contentStyle={tooltipStyle} cursor={{ fill: "rgba(255,255,255,0.05)" }} formatter={(value: number) => [fmt(value), "Day"]} labelFormatter={(_l, payload) => payload?.[0]?.payload?.date || ""} />
              <Bar dataKey="pnl" radius={[4, 4, 0, 0]}>
                {data.map((d) => <Cell key={d.date} fill={d.pnl >= 0 ? "#34d399" : "#fb7185"} />)}
              </Bar>
            </BarChart>
          </ResponsiveContainer>
        </div>
      </div>
    </div>
  );
}
