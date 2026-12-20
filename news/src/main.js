import { createApp } from 'vue'
import PrimeVue from 'primevue/config'
import ToastService from 'primevue/toastservice'
import Aura from '@primeuix/themes/aura'
import { definePreset } from '@primeuix/themes'
import 'primeicons/primeicons.css'
import './style.css'
import App from './App.vue'

// FlensNews brand preset: PrimeVue Aura with a warm orange primary
// color (matching the favicon/manifest), used across all PrimeVue
// components (buttons, select buttons, tags, skeletons, toasts).
const FlensNewsPreset = definePreset(Aura, {
  semantic: {
    primary: {
      50: '{orange.50}',
      100: '{orange.100}',
      200: '{orange.200}',
      300: '{orange.300}',
      400: '{orange.400}',
      500: '{orange.600}',
      600: '{orange.700}',
      700: '{orange.800}',
      800: '{orange.900}',
      900: '{orange.950}',
      950: '{orange.950}',
    },
  },
})

const app = createApp(App)

app.use(PrimeVue, {
  theme: {
    preset: FlensNewsPreset,
    options: {
      darkModeSelector: '.app-dark',
    },
  },
  ripple: true,
})
app.use(ToastService)
app.mount('#app')
