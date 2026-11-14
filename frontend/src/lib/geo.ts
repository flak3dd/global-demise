/**
 * CFR status → unified geopolitical token colors (mirrors tokens.css:
 * --geo-worsening: #f43f5e, --geo-unchanged: #f59e0b, --geo-improving: #2dd4bf, --geo-watch: #60a5fa).
 */
export const GEO_COLOR = "#f97316";

export const STATUS_COLOR: Record<string, string> = {
  worsening: "#f43f5e",
  unchanging: "#f59e0b",
  improving: "#2dd4bf",
  developing: "#60a5fa",
};

export const STATUS_ORDER = ["worsening", "unchanging", "improving", "developing"] as const;

export const STATUS_LABEL: Record<string, string> = {
  worsening: "Worsening",
  unchanging: "Unchanged",
  improving: "Improving",
  developing: "Watch / Dev",
};

export const statusColor = (s: string): string => STATUS_COLOR[s.toLowerCase()] ?? "#f59e0b";

export function stabilityLabel(score: number): string {
  if (score >= 70) return "Stable";
  if (score >= 50) return "Strained";
  if (score >= 30) return "Fragile";
  return "Volatile";
}

const SHORT: Record<string, string> = {
  "Conflict With Iran": "Iran",
  "Conflict in Yemen and the Red Sea": "Yemen / Red Sea",
  "Israeli-Palestinian Conflict": "Israel–Palestine",
  "Confrontation Over Taiwan": "Taiwan Strait",
  "Territorial Disputes in the South China Sea": "South China Sea",
  "Conflict in the Democratic Republic of Congo": "DR Congo",
};

export function shortName(name: string): string {
  if (SHORT[name]) return SHORT[name]!;
  return name
    .replace(
      /^(The )?(War|Conflict|Civil War|Criminal Violence|Violence|Instability|Political Instability|Violent Extremism|Power Struggle|Confrontation|Crisis|Tensions) (in|With|Over|Between) (the )?/i,
      "",
    )
    .replace(/ Conflict$/, "");
}
