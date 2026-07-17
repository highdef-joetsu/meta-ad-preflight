#!/usr/bin/env python3
"""meta-ad-preflight — guard against Meta ads that silently deliver with no image.

Meta serves an ad in many placements (Feed, Stories, Reels, ...). If a placement
is enabled on the ad set but no `asset_customization_rules` entry matches it, or
the matched image is too small for that surface, Meta delivers the ad *blank* —
the campaign spends budget on an image-less placement and nobody notices until
the report looks wrong.

This tool inspects every deliverable (status=ACTIVE) ad via the Marketing API and
fails (exit 1) if any of these hold, so you can gate it before flipping ACTIVE:

  1. Placement coverage: every enabled (platform x position) on the ad set must
     match at least one `asset_customization_rules` entry. An uncovered placement
     delivers blank.
  2. Image dimensions: each used label's image exists, is ACTIVE, and meets the
     minimum for its surface. Square 1:1 >= 1080x1080 / Vertical 9:16 >= 1080x1920
     / Portrait 4:5 >= 1080x1350. Undersized images are not rendered on Reels/Stories.
  3. Excluded placements: dead surfaces such as instream_video, reels_overlay,
     audience_network, threads must not be enabled.
  4. Auto-optimization opt-out: adapt_to_placement / advantage_plus_creative must
     be OPT_OUT so Meta does not re-crop/alter the creative and break the layout.

Usage (credentials come from environment variables):

    export META_ACCESS_TOKEN=...           # a token with ads_read on the account
    export META_AD_ACCOUNT_ID=act_123456   # the ad account to inspect
    python3 preflight.py                    # ACTIVE campaigns only
    python3 preflight.py <campaign_id>      # a single campaign
    python3 preflight.py --all              # include paused campaigns

Only ads whose own status is ACTIVE are inspected: a PAUSED campaign still holds
ACTIVE ads that deliver the moment it is resumed.
"""
import json
import os
import sys

import requests

API_VERSION = os.environ.get("META_API_VERSION", "v21.0")
BASE = f"https://graph.facebook.com/{API_VERSION}"
TOKEN = os.environ.get("META_ACCESS_TOKEN", "").strip()
ACCOUNT = os.environ.get("META_AD_ACCOUNT_ID", "").strip()

# --- Minimum image sizes per aspect ratio ---
MIN_SQUARE = (1080, 1080)       # 1:1
MIN_VERTICAL = (1080, 1920)     # 9:16
MIN_PORTRAIT_45 = (1080, 1350)  # 4:5

# --- Placements to keep out (dead / low-quality surfaces) ---
BAD_POSITIONS = {
    "facebook": {"instream_video", "facebook_reels_overlay", "marketplace", "search", "video_feeds", "right_hand_column"},
    "instagram": {"ig_search"},
}
BAD_PLATFORMS = {"threads", "audience_network", "messenger"}

VERTICAL_POSITIONS = {"story", "reels", "facebook_reels"}


def classify_ratio(w, h):
    """Return (aspect-ratio label, minimum size) for an image's dimensions."""
    if not w or not h:
        return "unknown", None
    r = w / h
    if abs(r - 1.0) <= 0.05:
        return "square(1:1)", MIN_SQUARE
    if abs(r - 9 / 16) <= 0.03:
        return "vertical(9:16)", MIN_VERTICAL
    if abs(r - 4 / 5) <= 0.03:
        return "portrait(4:5)", MIN_PORTRAIT_45
    return f"other({w}x{h}, r={r:.3f})", None


def expand_placements(spec):
    """Expand a targeting / customization spec into a set of (platform, position)."""
    out = set()
    plats = spec.get("publisher_platforms") or []
    fb = spec.get("facebook_positions") or []
    ig = spec.get("instagram_positions") or []
    if "facebook" in plats:
        for p in fb:
            out.add(("facebook", p))
    if "instagram" in plats:
        for p in ig:
            out.add(("instagram", p))
    # Record an excluded platform as a pseudo-placement so it surfaces as a violation.
    for bp in BAD_PLATFORMS:
        if bp in plats:
            out.add((bp, "*"))
    return out


def excluded_placements(enabled):
    """Return violation strings for any enabled placement on an excluded surface."""
    out = []
    for (plat, pos) in sorted(enabled):
        if plat in BAD_PLATFORMS:
            out.append(f"excluded platform enabled: {plat}")
        elif pos in BAD_POSITIONS.get(plat, set()):
            out.append(f"excluded placement enabled: {plat}/{pos}")
    return out


def coverage_gaps(enabled, covered):
    """Enabled placements (excluding dead platforms) that no rule covers."""
    return {p for p in enabled if p[0] not in BAD_PLATFORMS} - covered


def api_get(path, params=None):
    params = dict(params or {})
    params["access_token"] = TOKEN
    r = requests.get(f"{BASE}/{path}", params=params, timeout=60)
    r.raise_for_status()
    return r.json()


def check_ad(ad):
    """Inspect one ad and return (name, id, status, [violations])."""
    violations = []
    name = ad.get("name")
    ad_id = ad.get("id")
    status = ad.get("status")
    creative = ad.get("creative", {})
    cid = creative.get("id")

    adset = ad.get("adset", {})
    targeting = adset.get("targeting", {})
    enabled = expand_placements(targeting)

    violations.extend(excluded_placements(enabled))

    cdata = api_get(cid, {"fields": "asset_feed_spec,degrees_of_freedom_spec,object_story_spec"})
    afs = cdata.get("asset_feed_spec")
    if not afs:
        violations.append(
            "no asset_feed_spec (no per-placement image variants; vertical surfaces "
            "fall back to a 1:1 letterbox)"
        )
        return name, ad_id, status, violations

    dof = cdata.get("degrees_of_freedom_spec", {}).get("creative_features_spec", {})
    for feat in ("adapt_to_placement", "advantage_plus_creative"):
        st = dof.get(feat, {}).get("enroll_status")
        if st != "OPT_OUT":
            violations.append(f"{feat} is not OPT_OUT (currently: {st})")

    label_hash = {}
    for img in afs.get("images", []):
        for lbl in img.get("adlabels", []):
            label_hash[lbl.get("name")] = img.get("hash")

    rules = afs.get("asset_customization_rules", [])
    covered = set()
    rule_label_placements = []  # (label, {placements})
    for rule in rules:
        spec = rule.get("customization_spec", {})
        ph = expand_placements(spec)
        covered |= ph
        lbl = rule.get("image_label", {}).get("name")
        rule_label_placements.append((lbl, ph))

    for (plat, pos) in sorted(coverage_gaps(enabled, covered)):
        violations.append(f"*coverage gap: {plat}/{pos} matches no rule -> delivers with no image")

    used_labels = {lbl for lbl, _ in rule_label_placements if lbl}
    hashes = [label_hash[l] for l in used_labels if l in label_hash]
    if hashes:
        imgs = api_get(f"{ACCOUNT}/adimages", {"fields": "hash,width,height,status", "hashes": json.dumps(hashes)})
        dim = {i["hash"]: i for i in imgs.get("data", [])}
    else:
        dim = {}

    for lbl, placements in rule_label_placements:
        h = label_hash.get(lbl)
        if not h:
            violations.append(f"label '{lbl}' has no image hash")
            continue
        info = dim.get(h)
        if not info:
            violations.append(f"label '{lbl}' image (hash={h}) not found on the ad account")
            continue
        if info.get("status") != "ACTIVE":
            violations.append(f"label '{lbl}' image is not ACTIVE ({info.get('status')})")
        w, h_px = info.get("width"), info.get("height")
        cls, minsize = classify_ratio(w, h_px)
        is_vertical = any(pos in VERTICAL_POSITIONS for _, pos in placements)
        if is_vertical:
            need = MIN_VERTICAL
            if w < need[0] or h_px < need[1]:
                violations.append(
                    f"*vertical image too small: '{lbl}' {w}x{h_px} < required {need[0]}x{need[1]} "
                    f"({cls}) -> may not render on Reels/Stories"
                )
        elif minsize and (w < minsize[0] or h_px < minsize[1]):
            violations.append(
                f"image too small: '{lbl}' {w}x{h_px} < required {minsize[0]}x{minsize[1]} ({cls})"
            )

    return name, ad_id, status, violations


def main():
    if not TOKEN:
        print("ERROR: META_ACCESS_TOKEN is not set (see .env.example).", file=sys.stderr)
        sys.exit(2)
    if not ACCOUNT:
        print("ERROR: META_AD_ACCOUNT_ID is not set, e.g. act_123456 (see .env.example).", file=sys.stderr)
        sys.exit(2)

    arg = sys.argv[1] if len(sys.argv) > 1 else None
    if arg and arg.isdigit():
        campaigns = [{"id": arg, "name": f"campaign {arg}"}]
    else:
        include_paused = arg == "--all"
        camps = api_get(f"{ACCOUNT}/campaigns", {"fields": "id,name,status,effective_status", "limit": 200}).get("data", [])
        campaigns = [c for c in camps if include_paused or c.get("effective_status") == "ACTIVE"]

    if not campaigns:
        print("No campaigns to inspect (none ACTIVE). Use --all to inspect every campaign.")
        return

    total_violations = 0
    checked_ads = 0
    for camp in campaigns:
        ads = api_get(f"{camp['id']}/ads", {
            "fields": "id,name,status,effective_status,creative{id},adset{id,name,targeting}",
            "limit": 200,
        }).get("data", [])
        ads = [a for a in ads if a.get("status") == "ACTIVE"]
        if not ads:
            continue
        print(f"\n== campaign: {camp.get('name')} ({camp['id']})")
        for ad in ads:
            checked_ads += 1
            name, ad_id, _status, vios = check_ad(ad)
            if vios:
                total_violations += len(vios)
                print(f"  x FAIL  {name} ({ad_id})")
                for v in vios:
                    print(f"        - {v}")
            else:
                print(f"  o PASS  {name} ({ad_id})")

    print(f"\n{'=' * 60}")
    print(f"ads inspected: {checked_ads} / violations: {total_violations}")
    if total_violations:
        print("result: FAIL - do not flip ACTIVE until the above are fixed.")
        sys.exit(1)
    print("result: PASS - safe to deliver.")


if __name__ == "__main__":
    main()
