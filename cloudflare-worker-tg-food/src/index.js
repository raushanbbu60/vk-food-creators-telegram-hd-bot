function sleep(ms) {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

async function fetchVkJson(endpoint, params) {
  const qs = new URLSearchParams({ ...params, v: "5.199" });
  const url = `https://api.vk.com/method/${endpoint}?${qs.toString()}`;
  let lastErr;
  for (let attempt = 0; attempt < 3; attempt++) {
    try {
      const resp = await fetch(url, { method: "GET" });
      if (!resp.ok) throw new Error(`VK HTTP ${resp.status}`);
      const data = await resp.json();
      if (data.error) throw new Error(`VK API ${data.error.error_code}: ${data.error.error_msg}`);
      return data.response || {};
    } catch (err) {
      lastErr = err;
      if (attempt < 2) await sleep(600 * (attempt + 1));
    }
  }
  throw lastErr;
}

async function fetchLatestCreatorKey(ownerId, vkToken) {
  const [wall, vids] = await Promise.all([
    fetchVkJson("wall.get", { owner_id: ownerId, count: "8", access_token: vkToken }),
    fetchVkJson("video.get", { owner_id: ownerId, count: "8", access_token: vkToken }).catch(() => ({ items: [] })),
  ]);

  const candidates = [];
  for (const p of wall.items || []) {
    if (p.marked_as_ads === 1 || p.is_pinned === 1) continue;
    const hasMedia = (p.attachments || []).some((a) => a.type === "video" || a.type === "photo");
    if (hasMedia && p.id) {
      candidates.push({ key: `wall_${p.id}`, ts: Number(p.date || 0) });
    }
  }
  for (const v of vids.items || []) {
    if (v.id && v.owner_id) {
      candidates.push({ key: `vid_${v.owner_id}_${v.id}`, ts: Number(v.date || 0) });
    }
  }
  if (candidates.length === 0) return null;
  candidates.sort((a, b) => a.ts - b.ts);
  return candidates[candidates.length - 1].key;
}

async function triggerGithubWorkflow(env) {
  const url = `https://api.github.com/repos/${env.GITHUB_OWNER}/${env.GITHUB_REPO}/actions/workflows/${env.GITHUB_WORKFLOW}/dispatches`;
  let lastErr;
  for (let attempt = 0; attempt < 3; attempt++) {
    try {
      const resp = await fetch(url, {
        method: "POST",
        headers: {
          Authorization: `Bearer ${env.GITHUB_PAT}`,
          Accept: "application/vnd.github+json",
          "User-Agent": "vk-tg-food-watcher",
          "Content-Type": "application/json",
        },
        body: JSON.stringify({ ref: env.GITHUB_REF || "main" }),
      });
      if (resp.ok) return;
      throw new Error(`GitHub dispatch failed (${resp.status}): ${(await resp.text()).slice(0, 200)}`);
    } catch (err) {
      lastErr = err;
      if (attempt < 2) await sleep(1000 * (attempt + 1));
    }
  }
  throw lastErr;
}

export default {
  async fetch() {
    return new Response("VK 2-Creator Food HD Telegram 1-minute watcher is active.\n", {
      status: 200,
      headers: { "content-type": "text/plain; charset=utf-8" },
    });
  },

  async scheduled(event, env, ctx) {
    const creators = (env.VK_CREATOR_IDS || "-235983344,-236018807")
      .split(",")
      .map((s) => s.trim())
      .filter(Boolean);

    const latestEntries = await Promise.all(
      creators.map(async (oid) => ({ oid, key: await fetchLatestCreatorKey(oid, env.VK_TOKEN) }))
    );

    const updates = [];
    for (const { oid, key } of latestEntries) {
      if (!key) continue;
      const seenKey = `seen:${oid}`;
      let seen = [];
      try {
        const raw = await env.VK_TG_FOOD_STATE.get(seenKey);
        if (raw) seen = JSON.parse(raw);
      } catch (_) {}
      if (!Array.isArray(seen)) seen = [];
      if (!seen.includes(key)) {
        seen.push(key);
        updates.push({ oid, key, seenKey, seen: seen.slice(-30) });
      }
    }

    if (updates.length > 0) {
      await triggerGithubWorkflow(env);
      await Promise.all(
        updates.map((u) => env.VK_TG_FOOD_STATE.put(u.seenKey, JSON.stringify(u.seen)))
      );
      console.log(`New VK food item(s): ${updates.map((u) => `${u.oid}:${u.key}`).join(", ")}. Triggered GitHub Actions.`);
    } else {
      console.log(`Checked ${creators.join(", ")}; no new items.`);
    }
  },
};
