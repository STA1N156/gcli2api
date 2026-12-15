/** @type {import('tailwindcss').Config} */
export default {
  content: ["./index.html", "./src/**/*.{js,ts,jsx,tsx}"],
  darkMode: "class",
  theme: {
    extend: {
      colors: {
        gray: { 100: "var(--ink)", 200: "var(--ink)", 300: "var(--text)", 400: "var(--muted)", 500: "var(--muted)" },
        dark: { 500: "var(--muted)", 600: "var(--outline)", 700: "rgb(var(--line) / <alpha-value>)",
          800: "var(--soft)", 900: "rgb(var(--surface) / <alpha-value>)", 950: "var(--page)" },
        purple: { 300: "var(--accent)", 400: "var(--accent)", 500: "rgb(var(--primary) / <alpha-value>)" },
        red: { 300: "var(--red)", 400: "var(--red)" },
        emerald: { 300: "var(--accent)", 400: "var(--accent)" },
        green: { 400: "var(--accent)" }, amber: { 400: "var(--amber)" }, blue: { 400: "var(--blue)" },
      },
    },
  },
  plugins: [],
};
