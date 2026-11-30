// React Bits — ShinyText (zero-dependency pure CSS shimmer)
// Inspired by: https://www.reactbits.dev/text-animations/shiny-text
// License: MIT

import type React from "react";
import "./ShinyText.css";

interface ShinyTextProps {
  text: string;
  disabled?: boolean;
  speed?: number;
  className?: string;
  color?: string;
  shineColor?: string;
  spread?: number;
  yoyo?: boolean;
  pauseOnHover?: boolean;
  direction?: "left" | "right";
  delay?: number;
}

const ShinyText = ({
  text,
  disabled = false,
  speed = 2,
  className = "",
  color = "#b5b5b5",
  shineColor = "#ffffff",
  spread = 120,
  yoyo = false,
  pauseOnHover = false,
  direction = "left",
  delay = 0,
}: ShinyTextProps) => {
  const gradientStyle: React.CSSProperties = {
    backgroundImage: `linear-gradient(${spread}deg, ${color} 0%, ${color} 35%, ${shineColor} 50%, ${color} 65%, ${color} 100%)`,
    backgroundSize: "200% auto",
    WebkitBackgroundClip: "text",
    backgroundClip: "text",
    WebkitTextFillColor: "transparent",
    animationName: disabled ? "none" : "shiny-text-sweep",
    animationDuration: `${speed}s`,
    animationDelay: `${delay}s`,
    animationTimingFunction: "linear",
    animationIterationCount: "infinite",
    animationDirection: yoyo
      ? direction === "right"
        ? "alternate-reverse"
        : "alternate"
      : direction === "right"
        ? "reverse"
        : "normal",
  };

  return (
    <span
      className={`shiny-text ${pauseOnHover ? "is-pausable" : ""} ${className}`.trim()}
      style={gradientStyle}
    >
      {text}
    </span>
  );
};

export default ShinyText;
