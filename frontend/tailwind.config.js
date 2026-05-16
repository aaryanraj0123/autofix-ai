/** @type {import('tailwindcss').Config} */
export default {
  content: ["./index.html", "./src/**/*.{js,ts,jsx,tsx}"],
  darkMode: "class",
  theme: {
    extend: {
      fontFamily: { mono: ["JetBrains Mono", "Fira Code", "ui-monospace", "monospace"] },
      colors: {
        gray: {
          950: "#0a0a0f",
          900: "#111118",
          800: "#1e1e2e",
          700: "#313244",
          600: "#45475a",
          500: "#585b70",
          400: "#6c6f85",
          300: "#7c7f93",
          200: "#bac2de",
          100: "#cdd6f4",
        },
      },
      animation: {
        "pulse-slow": "pulse 3s cubic-bezier(0.4, 0, 0.6, 1) infinite",
      },
    },
  },
  plugins: [],
};
