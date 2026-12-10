"use client";

/**
 * LeagueShare — the two things an organizer needs to grow a league
 * (2026-12-10, "how do we get users"):
 *
 *  1. LeagueInviteSheet — the league's reusable link plus a ready-made
 *     message, one tap to share or copy. The hardest step for the person
 *     recruiting is writing the ask; we write it for them (editable).
 *  2. ShareCardButton — the standings as an image, so the weekly card can
 *     go into any group chat. Other leagues have no one composing a Monday
 *     text for them; this is their text.
 *
 * The image shows first names and nets only — never a health reading.
 */

import { useEffect, useState } from "react";
import { api, type LeagueInvite } from "@/lib/api";

type Nav = { canShare?: (d?: { files?: File[] }) => boolean; share?: (d?: unknown) => Promise<void> } | undefined;
const nav = (): Nav => (typeof navigator !== "undefined" ? (navigator as unknown as Nav) : undefined);

async function copyText(text: string): Promise<boolean> {
  try { await navigator.clipboard.writeText(text); return true; } catch { return false; }
}

// ── Invite sheet ────────────────────────────────────────────────────────────

export function LeagueInviteSheet({ leagueId, onClose, onSwitch }: {
  leagueId?: number | null;
  onClose: () => void;
  /** Called with a league id after the player starts (or leaves into) another league. */
  onSwitch?: (leagueId: number) => void;
}) {
  const [inv, setInv] = useState<LeagueInvite | null>(null);
  const [failed, setFailed] = useState(false);
  const [message, setMessage] = useState("");
  const [name, setName] = useState("");
  const [renaming, setRenaming] = useState(false);
  const [status, setStatus] = useState("");
  const [starting, setStarting] = useState(false);
  const [newName, setNewName] = useState("");

  useEffect(() => {
    let cancelled = false;
    api.friends.leagueInvite(leagueId)
      .then(r => { if (!cancelled) { setInv(r); setMessage(r.message); setName(r.league.name); } })
      .catch(() => { if (!cancelled) setFailed(true); });
    return () => { cancelled = true; };
  }, [leagueId]);

  const flash = (s: string) => { setStatus(s); setTimeout(() => setStatus(cur => (cur === s ? "" : cur)), 2500); };

  const handleShare = async () => {
    if (!inv) return;
    const n = nav();
    try {
      if (n?.share) { await n.share({ text: message, title: "BackNine" }); flash("Shared"); return; }
    } catch (e) {
      if (e instanceof Error && e.name === "AbortError") return;
    }
    if (await copyText(message)) flash("Message copied — paste it into a text");
  };

  const saveName = async () => {
    const clean = name.trim();
    if (!inv || clean.length < 2) return;
    try {
      const r = await api.friends.renameLeague(clean, inv.league.id);
      setInv({ ...inv, league: { ...inv.league, name: r.name } });
      setRenaming(false);
      flash("League renamed");
    } catch { flash("Couldn't rename — try again"); }
  };

  const startLeague = async () => {
    const clean = newName.trim();
    if (clean.length < 2) { flash("Give the league a name"); return; }
    try {
      const r = await api.friends.createLeague(clean);
      if (onSwitch) onSwitch(r.league.id); else onClose();
    } catch (e) {
      flash(e instanceof Error && e.message ? e.message : "Couldn't start the league — try again");
    }
  };

  const leave = async () => {
    if (!inv) return;
    if (!window.confirm(`Leave ${inv.league.name}? You'll come off its card. Your other leagues stay.`)) return;
    try {
      await api.friends.leaveLeague(inv.league.id);
      const other = (inv.leagues ?? []).find(l => l.id !== inv.league.id);
      if (other && onSwitch) onSwitch(other.id); else { try { localStorage.removeItem("bn_league"); } catch { /* noop */ } window.location.reload(); }
    } catch { flash("Couldn't leave — try again"); }
  };

  return (
    <div className="fixed inset-0 z-50 bg-black/50 backdrop-blur-sm flex items-end sm:items-center justify-center p-0 sm:p-4" onClick={onClose}>
      <div className="bg-white w-full sm:max-w-md rounded-t-3xl sm:rounded-3xl shadow-2xl max-h-[92vh] overflow-y-auto" onClick={e => e.stopPropagation()}>
        <div className="sticky top-0 bg-white/95 backdrop-blur border-b border-gray-100 px-5 py-3 flex items-center justify-between">
          <div className="min-w-0">
            <h2 className="text-sm font-bold text-gray-900 truncate">Invite to {inv?.league.name ?? "your league"}</h2>
            <p className="text-[11px] text-gray-600">Anyone who joins with your link lands on your card</p>
          </div>
          <button onClick={onClose} aria-label="Close" className="text-gray-500 hover:text-gray-800 text-xl leading-none px-2">×</button>
        </div>

        <div className="px-5 py-4 space-y-4">
          {failed && <p className="text-sm text-red-600">Couldn&apos;t load your invite. Close this and try again.</p>}
          {!inv && !failed && <div className="h-32 rounded-xl bg-gray-50 animate-pulse" />}
          {inv && (
            <>
              <div>
                <label className="block text-[11px] font-semibold uppercase tracking-wide text-gray-500 mb-1">Your message</label>
                <textarea
                  value={message}
                  onChange={e => setMessage(e.target.value)}
                  rows={6}
                  className="w-full rounded-xl border border-gray-200 bg-gray-50 px-3 py-2 text-sm text-gray-900 leading-relaxed focus:outline-none focus:border-[#1B3829]"
                />
                <p className="mt-1 text-[11px] text-gray-500">Edit it to sound like you. Keep the link.</p>
              </div>

              <div className="flex gap-2">
                <button onClick={handleShare} className="flex-1 rounded-xl bg-[#1B3829] hover:bg-[#2D6A4F] text-white text-sm font-semibold py-2.5 transition-colors">
                  Send invite
                </button>
                <button
                  onClick={async () => { if (await copyText(inv.url)) flash("Link copied"); }}
                  className="rounded-xl border border-gray-200 text-sm font-semibold text-gray-800 px-4 py-2.5 hover:bg-gray-50"
                >
                  Copy link
                </button>
              </div>
              <p className="text-[11px] text-gray-500 break-all">{inv.url}</p>
              {status && <p className="text-xs font-semibold text-[#1B3829]">{status}</p>}

              {inv.league.is_owner && (
                <div className="border-t border-gray-100 pt-3">
                  {renaming ? (
                    <div className="flex gap-2">
                      <input
                        value={name}
                        onChange={e => setName(e.target.value)}
                        maxLength={40}
                        className="flex-1 rounded-lg border border-gray-200 px-3 py-2 text-sm text-gray-900 focus:outline-none focus:border-[#1B3829]"
                      />
                      <button onClick={saveName} className="rounded-lg bg-[#1B3829] text-white text-xs font-semibold px-3">Save</button>
                    </div>
                  ) : (
                    <button onClick={() => setRenaming(true)} className="text-[11px] font-semibold text-[#1B3829] hover:underline">
                      Rename the league
                    </button>
                  )}
                </div>
              )}

              <div className="border-t border-gray-100 pt-3 space-y-2">
                <p className="text-[11px] font-semibold uppercase tracking-wide text-gray-500">Another group?</p>
                {starting ? (
                  <div className="flex gap-2">
                    <input
                      value={newName}
                      onChange={e => setNewName(e.target.value)}
                      maxLength={40}
                      placeholder="e.g. The Family Card"
                      className="flex-1 rounded-lg border border-gray-200 px-3 py-2 text-sm text-gray-900 focus:outline-none focus:border-[#1B3829]"
                    />
                    <button onClick={startLeague} className="rounded-lg bg-[#1B3829] text-white text-xs font-semibold px-3">Start</button>
                  </div>
                ) : (
                  <button onClick={() => setStarting(true)} className="text-xs font-semibold text-[#1B3829] hover:underline">
                    + Start another league
                  </button>
                )}
                <p className="text-[11px] text-gray-500 leading-relaxed">
                  You stay in {inv.league.name} and play both — your strokes are the same on every card, only the company changes.
                  Or send someone{" "}
                  <span className="font-semibold text-gray-700">{inv.start_url.replace(/^https?:\/\/(www\.)?/, "")}</span>{" "}
                  to run their own.
                </p>
                {(inv.leagues?.length ?? 0) > 1 && (
                  <button onClick={leave} className="text-[11px] text-gray-500 hover:text-red-600 underline">
                    Leave {inv.league.name}
                  </button>
                )}
              </div>
            </>
          )}
        </div>
      </div>
    </div>
  );
}

// ── Share card (standings as an image) ───────────────────────────────────────

export interface ShareCardRow { name: string; net: number | null; on_hold?: boolean }

export interface ShareCardSpec {
  leagueName: string;
  heading: string;          // "Final card" | "Standings"
  weekLabel: string;        // "Week of Dec 1"
  rows: ShareCardRow[];
  footnote?: string;        // "Coffee's on Jenna."
}

const fmtNet = (n: number | null) => (n == null ? "—" : n === 0 ? "E" : n > 0 ? `+${n}` : `−${Math.abs(n)}`);
const first = (s: string) => (s || "Friend").trim().split(/\s+/)[0];

function renderLeagueCard(spec: ShareCardSpec): HTMLCanvasElement {
  const rows = spec.rows.slice(0, 8);
  const W = 1080, rowH = 104, top = 380, H = top + rows.length * rowH + 250;
  const c = document.createElement("canvas");
  c.width = W; c.height = H;
  const g = c.getContext("2d")!;
  const grad = g.createLinearGradient(0, 0, W, H);
  grad.addColorStop(0, "#1B3829"); grad.addColorStop(1, "#2D6A4F");
  g.fillStyle = grad; g.fillRect(0, 0, W, H);

  const font = (px: number, weight = 600) => `${weight} ${px}px -apple-system, "Segoe UI", Helvetica, Arial, sans-serif`;
  g.textBaseline = "alphabetic";

  g.fillStyle = "#86efac"; g.font = font(34, 700);
  g.fillText("⛳ BACKNINE", 80, 120);
  g.fillStyle = "#ffffff"; g.font = font(72, 800);
  g.fillText(spec.leagueName.slice(0, 24), 80, 220);
  g.fillStyle = "rgba(255,255,255,0.75)"; g.font = font(38, 500);
  g.fillText(`${spec.heading} · ${spec.weekLabel}`, 80, 285);

  const medals = ["🥇", "🥈", "🥉"];
  let rank = 0;
  rows.forEach((r, i) => {
    const y = top + i * rowH;
    g.fillStyle = i % 2 === 0 ? "rgba(255,255,255,0.10)" : "rgba(255,255,255,0.05)";
    g.fillRect(60, y, W - 120, rowH - 14);
    const scored = r.net != null && !r.on_hold;
    if (scored) rank += 1;
    g.textAlign = "left";
    g.fillStyle = "#ffffff"; g.font = font(46, 700);
    g.fillText(scored && rank <= 3 ? medals[rank - 1] : scored ? `${rank}` : "·", 92, y + 62);
    g.font = font(46, 600);
    g.fillText(first(r.name).slice(0, 16), 190, y + 62);
    g.textAlign = "right";
    if (r.on_hold) {
      g.fillStyle = "rgba(255,255,255,0.7)"; g.font = font(32, 500);
      g.fillText("medical hold", W - 92, y + 60);
    } else {
      g.fillStyle = r.net == null ? "rgba(255,255,255,0.6)" : r.net > 0 ? "#86efac" : r.net < 0 ? "#fca5a5" : "#ffffff";
      g.font = font(54, 800);
      g.fillText(fmtNet(r.net), W - 92, y + 64);
    }
  });

  g.textAlign = "left";
  const fy = top + rows.length * rowH + 60;
  if (spec.footnote) {
    g.fillStyle = "#ffffff"; g.font = font(40, 600);
    g.fillText(spec.footnote.slice(0, 44), 80, fy);
  }
  g.fillStyle = "rgba(255,255,255,0.7)"; g.font = font(30, 500);
  g.fillText("Strokes gained against your own usual · scored by your watch", 80, fy + 70);
  g.fillStyle = "#86efac"; g.font = font(34, 700);
  g.fillText("Start your own league: backnine.health/start", 80, fy + 130);
  return c;
}

const toBlob = (c: HTMLCanvasElement) => new Promise<Blob | null>(res => c.toBlob(b => res(b), "image/png"));

export function ShareCardButton({ spec, className }: { spec: ShareCardSpec; className?: string }) {
  const [status, setStatus] = useState("");
  const [busy, setBusy] = useState(false);

  const share = async () => {
    if (busy) return;
    setBusy(true);
    try {
      const blob = await toBlob(renderLeagueCard(spec));
      if (!blob) { setStatus("Couldn't make the image"); return; }
      const n = nav();
      const file = new File([blob], "backnine-card.png", { type: "image/png" });
      if (n?.canShare && n.share && n.canShare({ files: [file] })) {
        await n.share({ files: [file], title: "BackNine" });
        setStatus("Shared");
        return;
      }
      const url = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = url; a.download = "backnine-card.png"; a.click();
      URL.revokeObjectURL(url);
      setStatus("Image saved");
    } catch (e) {
      if (!(e instanceof Error && e.name === "AbortError")) setStatus("Couldn't share — try again");
    } finally {
      setBusy(false);
      setTimeout(() => setStatus(""), 2500);
    }
  };

  return (
    <button onClick={share} disabled={busy} className={className ?? "text-[11px] font-semibold text-[#1B3829] hover:underline disabled:opacity-50"}>
      {status || (busy ? "Making image…" : "Share card")}
    </button>
  );
}
