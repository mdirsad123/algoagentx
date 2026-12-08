"use client";

import { useCallback, useEffect, useState } from "react";

export interface ReplyTemplate {
  id: string;
  title: string;
  body: string;
  builtIn?: boolean;
}

/**
 * Canned replies. Placeholders are filled when inserted into the composer:
 * {{customer_name}}, {{ticket_subject}}, {{admin_name}}. Admins always review before sending.
 */
export const BUILT_IN_TEMPLATES: ReplyTemplate[] = [
  {
    id: "ack",
    title: "Acknowledge & investigating",
    body: "Hi {{customer_name}},\n\nThanks for reaching out about \"{{ticket_subject}}\". We're looking into this now and will update you here as soon as we know more.\n\nBest regards,\n{{admin_name}}\nAlgoAgentX Support",
    builtIn: true,
  },
  {
    id: "more-info",
    title: "Request more details",
    body: "Hi {{customer_name}},\n\nTo help us investigate, could you please share:\n- The page where it happened\n- The exact error message (a screenshot is ideal)\n- The approximate time it occurred\n\nYou can attach files by replying to this ticket.\n\nThanks,\n{{admin_name}}",
    builtIn: true,
  },
  {
    id: "resolved",
    title: "Resolved - please confirm",
    body: "Hi {{customer_name}},\n\nThis should now be resolved. Could you please check and let us know if everything works as expected? If we don't hear back, we'll close this ticket.\n\nBest regards,\n{{admin_name}}",
    builtIn: true,
  },
  {
    id: "password-reset",
    title: "Password reset steps",
    body: "Hi {{customer_name}},\n\nYou can reset your password from the Forgot Password page using your account email. The reset link is valid for 30 minutes and can be used once. Please check your spam folder if it doesn't arrive.\n\nBest regards,\n{{admin_name}}",
    builtIn: true,
  },
  {
    id: "feature-access",
    title: "Broker / live trading access",
    body: "Hi {{customer_name}},\n\nBroker integration and live trading are restricted features enabled for eligible accounts after an individual review. We've noted your request and will follow up here.\n\nBest regards,\n{{admin_name}}",
    builtIn: true,
  },
  {
    id: "credits",
    title: "Credits explanation",
    body: "Hi {{customer_name}},\n\nEach backtest uses credits based on its size (for example timeframe and date range); the exact cost is shown before you run it. Plan credits refill with your subscription, and top-ups are available on the Credits page.\n\nBest regards,\n{{admin_name}}",
    builtIn: true,
  },
];

export function fillTemplate(body: string, values: { customer_name?: string | null; ticket_subject?: string | null; admin_name?: string | null }) {
  return body
    .replace(/\{\{\s*customer_name\s*\}\}/g, values.customer_name || "there")
    .replace(/\{\{\s*ticket_subject\s*\}\}/g, values.ticket_subject || "your request")
    .replace(/\{\{\s*admin_name\s*\}\}/g, values.admin_name || "AlgoAgentX Support");
}

const STORAGE_KEY = "aax.admin.support.templates.v1";
const MAX_CUSTOM = 30;

/** Personal templates stored in this browser only (no customer data is saved here). */
export function useCustomTemplates() {
  const [templates, setTemplates] = useState<ReplyTemplate[]>([]);

  useEffect(() => {
    try {
      const raw = window.localStorage.getItem(STORAGE_KEY);
      const parsed = raw ? JSON.parse(raw) : [];
      if (Array.isArray(parsed)) {
        setTemplates(parsed.filter((t) => t && typeof t.title === "string" && typeof t.body === "string").slice(0, MAX_CUSTOM));
      }
    } catch {
      setTemplates([]);
    }
  }, []);

  const persist = useCallback((next: ReplyTemplate[]) => {
    setTemplates(next);
    try {
      window.localStorage.setItem(STORAGE_KEY, JSON.stringify(next));
    } catch {
      /* storage full or disabled: keep in memory */
    }
  }, []);

  const add = useCallback(
    (title: string, body: string) => {
      const entry = { id: `custom-${Date.now()}`, title: title.trim().slice(0, 80), body: body.slice(0, 5000) };
      persist([entry, ...templates].slice(0, MAX_CUSTOM));
      return entry;
    },
    [persist, templates],
  );

  const remove = useCallback((id: string) => persist(templates.filter((t) => t.id !== id)), [persist, templates]);

  return { templates, add, remove };
}
