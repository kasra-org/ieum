import containerQueries from "@tailwindcss/container-queries";
import forms from "@tailwindcss/forms";
import typography from "@tailwindcss/typography";
import flowbitePlugin from 'flowbite/plugin'

/** @type {import('tailwindcss').Config} */
export default {
  content: ['./src/**/*.{html,js,svelte,ts}', './node_modules/flowbite-svelte/**/*.{html,js,svelte,ts}'],
  darkMode: 'selector',
  theme: {
    extend: {
      colors: {
        // flowbite-svelte
        primary: {
          50: '#EEF5FF',
          100: '#D9E8FF',
          200: '#BCD6FF',
          300: '#8EBBFF',
          400: '#5996FC',
          500: '#3478F6',
          600: '#1F68EB',
          700: '#1A5AD7',
          800: '#1849AE',
          900: '#193F89',
        },
      }
    }
  },
  plugins: [typography, forms, containerQueries, flowbitePlugin]
};
