"use client";

import {
  Bar,
  BarChart as ReBarChart,
  ResponsiveContainer,
  Tooltip,
  XAxis,
  YAxis,
} from "recharts";

interface BarChartProps {
  type?: "monthly" | "state" | "court";
  data?: { name: string; total: number }[];
  onClick: (data:any) => void; // ✅ Accept data as prop
}

export function BarChart({ type = "monthly", data = [], onClick }: BarChartProps) {
  const hasData = data && data.length > 0;
  
  // Determine bar color based on chart type
  const barColor = type === "court" ? "#38A169" : "blue"; // Green for 'court', blue for others

  return hasData ? (
    <ResponsiveContainer width="100%" height={350}>
      <ReBarChart data={data} barCategoryGap={20}>
        <XAxis
          dataKey="name"
          stroke="#8490A7"
          fontSize={12}
          tickLine={false}
          axisLine={false}
        />
        <YAxis
          stroke="#8490A7"
          fontSize={12}
          tickLine={false}
          axisLine={false}
          tickFormatter={(value) => value.toLocaleString()}
        />
        <Tooltip
          cursor={{ fill: "rgba(139, 92, 246, 0.08)" }}
          contentStyle={{
            backgroundColor: "#1C2540",
            border: "1px solid rgba(196, 181, 253, 0.22)",
            color: "#F8FAFC",
            borderRadius: "5px",
            padding: "5px",
          }}
        />
        <Bar dataKey="total" fill={barColor} radius={[4, 4, 0, 0]} onClick={onClick} />
      </ReBarChart>
    </ResponsiveContainer>
  ) : (
    <div className="text-center text-ink-secondary py-20">No record found</div>
  );
}
