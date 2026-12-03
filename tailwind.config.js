/** @type {import('tailwindcss').Config} */
module.exports = {
  content: [
    "./templates/**/*.html",
    "./apps/**/*.py",
  ],
  theme: {
    extend: {
      colors: {
        brand: {
          900: "#1E1B4B",
          600: "#4F46E5",
          700: "#4338CA",
        },
        accent: {
          500: "#F59E0B",
        },
        bg: "#F3F4FA",
        surface: "#FFFFFF",
        line: "#E2E8F0",
        ink: {
          DEFAULT: "#0F172A",
          soft: "#475569",
          muted: "#64748B",
        },
      },
      fontFamily: {
        sans: ["Vazirmatn", "Tahoma", "sans-serif"],
      },
      borderRadius: {
        card: "18px",
        tile: "18px",
        field: "12px",
        cta: "14px",
        pill: "999px",
      },
    },
  },
  plugins: [],
};
