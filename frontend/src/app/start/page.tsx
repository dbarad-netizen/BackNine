"use client";

/**
 * /start — the "start your own league" link (2026-12-10). It goes at the
 * bottom of the Monday card and on every shared standings image, for a
 * player to forward to someone in another group. Whoever signs up without
 * an invite link gets a league of their own and becomes its organizer, so
 * this only has to land them on the pitch and count the tap.
 */

import { useEffect } from "react";
import { useRouter } from "next/navigation";

export default function StartLeague() {
  const router = useRouter();
  useEffect(() => {
    try { localStorage.setItem("bn_from_start", "1"); } catch { /* noop */ }
    router.replace("/?from=start");
  }, [router]);
  return (
    <main className="min-h-screen bg-[#0a1310] flex items-center justify-center text-sm text-zinc-400">
      Opening BackNine…
    </main>
  );
}
