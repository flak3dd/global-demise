import type { SVGProps } from "react";

type P = SVGProps<SVGSVGElement> & { size?: number };

const base = (size: number): SVGProps<SVGSVGElement> => ({
  width: size,
  height: size,
  viewBox: "0 0 16 16",
  fill: "none",
  stroke: "currentColor",
  strokeWidth: 1.5,
  strokeLinecap: "round",
  strokeLinejoin: "round",
  "aria-hidden": true,
  focusable: false,
});

export const IconPlay = ({ size = 14, ...p }: P) => (
  <svg {...base(size)} {...p}>
    <path d="M5 3.5v9l7-4.5z" fill="currentColor" stroke="none" />
  </svg>
);

export const IconPause = ({ size = 14, ...p }: P) => (
  <svg {...base(size)} {...p}>
    <path d="M5 3.5v9M11 3.5v9" strokeWidth={2.2} />
  </svg>
);

export const IconFlatten = ({ size = 14, ...p }: P) => (
  <svg {...base(size)} {...p}>
    <path d="M2 4.5c2 0 2.5 3 4 3s2-5 4-5 2 5 4 5M2 12h12" />
  </svg>
);

export const IconHazard = ({ size = 14, ...p }: P) => (
  <svg {...base(size)} {...p}>
    <path d="M8 1.8 15 14H1z" fill="currentColor" stroke="none" opacity={0.18} />
    <path d="M8 1.8 15 14H1zM8 6v3.6M8 11.6v.2" />
  </svg>
);

export const IconClose = ({ size = 12, ...p }: P) => (
  <svg {...base(size)} {...p}>
    <path d="M4 4l8 8M12 4l-8 8" />
  </svg>
);

export const IconKey = ({ size = 14, ...p }: P) => (
  <svg {...base(size)} {...p}>
    <circle cx="5" cy="8" r="2.6" />
    <path d="M7.6 8H14M12 8v2.4M14 8v1.8" />
  </svg>
);

export const IconShield = ({ size = 13, ...p }: P) => (
  <svg {...base(size)} {...p}>
    <path d="M8 1.8 13.5 4v4c0 3.2-2.3 5.2-5.5 6.4C4.8 13.2 2.5 11.2 2.5 8V4z" />
    <path d="M5.8 8.1l1.5 1.5 3-3.1" />
  </svg>
);

export const IconPulse = ({ size = 13, ...p }: P) => (
  <svg {...base(size)} {...p}>
    <path d="M1.5 8h3l1.8-4.5 3 9 2-4.5h3.2" />
  </svg>
);

export const IconGlobe = ({ size = 13, ...p }: P) => (
  <svg {...base(size)} {...p}>
    <circle cx="8" cy="8" r="6" />
    <path d="M2 8h12M8 2c1.8 1.8 2.6 3.8 2.6 6S9.8 12.2 8 14c-1.8-1.8-2.6-3.8-2.6-6S6.2 3.8 8 2z" />
  </svg>
);

export const IconRailCollapse = ({ size = 14, ...p }: P) => (
  <svg {...base(size)} {...p}>
    <rect x="2" y="2.5" width="12" height="11" rx="1.5" />
    <path d="M6 2.5v11M10.5 6.2 8.5 8l2 1.8" />
  </svg>
);

export const IconRailExpand = ({ size = 14, ...p }: P) => (
  <svg {...base(size)} {...p}>
    <rect x="2" y="2.5" width="12" height="11" rx="1.5" />
    <path d="M5.5 2.5v11M8.2 6.2 10.2 8l-2 1.8" />
  </svg>
);

/** Event-level glyphs: shape + colour, so level is never colour-only. */
export const LevelGlyph = ({ level, size = 12 }: { level: string; size?: number }) => {
  switch (level) {
    case "warn":
      return (
        <svg {...base(size)} className="glyph glyph-warn">
          <path d="M8 2 14.5 13.5h-13z" />
        </svg>
      );
    case "error":
      return (
        <svg {...base(size)} className="glyph glyph-error">
          <rect x="2.5" y="2.5" width="11" height="11" />
          <path d="M5.5 5.5l5 5M10.5 5.5l-5 5" />
        </svg>
      );
    case "trade":
      return (
        <svg {...base(size)} className="glyph glyph-trade">
          <path d="M8 1.8 14.2 8 8 14.2 1.8 8z" fill="currentColor" fillOpacity={0.25} />
        </svg>
      );
    default:
      return (
        <svg {...base(size)} className="glyph glyph-info">
          <circle cx="8" cy="8" r="5" />
        </svg>
      );
  }
};

export const IconLock = ({ size = 13, ...p }: P) => (
  <svg {...base(size)} {...p}>
    <rect x="3" y="7" width="10" height="7" rx="1.5" />
    <path d="M5.2 7V5a2.8 2.8 0 0 1 5.6 0v2" />
  </svg>
);

export const IconUnlock = ({ size = 13, ...p }: P) => (
  <svg {...base(size)} {...p}>
    <rect x="3" y="7" width="10" height="7" rx="1.5" />
    <path d="M5.2 7V5a2.8 2.8 0 0 1 5.5-.7" />
  </svg>
);

export const IconMore = ({ size = 14, ...p }: P) => (
  <svg {...base(size)} {...p}>
    <path d="M3.5 8h.01M8 8h.01M12.5 8h.01" strokeWidth={2.4} />
  </svg>
);
