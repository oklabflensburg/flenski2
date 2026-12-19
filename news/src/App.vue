<script setup>
import { computed, onMounted, ref, watch } from 'vue'
import SelectButton from 'primevue/selectbutton'
import DatePicker from 'primevue/datepicker'
import Select from 'primevue/select'
import Button from 'primevue/button'
import Card from 'primevue/card'
import Tag from 'primevue/tag'
import Message from 'primevue/message'
import Skeleton from 'primevue/skeleton'
import { useToast } from 'primevue/usetoast'
import {
  DE_LOCALE,
  PERIODS,
  entryForDate,
  fetchArchiveIndex,
  fetchArchivedFeed,
  fetchFeed,
  formatDate,
  formatRange,
  isoWeek,
  parseIsoDate,
} from './api'

const toast = useToast()

const period = ref('daily')
const activePeriod = computed(() =>
  PERIODS.find((p) => p.value === period.value),
)
const items = ref([])
const loading = ref(false)
const error = ref(null)
const empty = ref(false)

// --- pick a day, a week or a month ---------------------------------------
// The archive index lists every stored digest per period (newest
// first). The user picks a concrete day / week / month in the
// calendar; the digest whose window covers that date is shown.
// Without an archive yet (before the first cron runs) the current
// feed files are shown as-is.
const archiveIndex = ref(null)
const entries = computed(() => archiveIndex.value?.[period.value] ?? [])
const hasArchive = computed(() => entries.value.length > 0)
const pickedDate = ref(null)

const selectedEntry = computed(() =>
  entryForDate(period.value, pickedDate.value, entries.value),
)

// Calendar navigation bounds: the archive's time span (up to today)
const minDate = computed(() =>
  entries.value.length
    ? parseIsoDate(entries.value[entries.value.length - 1].start)
    : null,
)
const maxDate = computed(() => new Date())

// Default selection when switching the period: the newest digest
watch(period, () => {
  pickedDate.value = entries.value.length
    ? parseIsoDate(entries.value[0].start)
    : null
})

const isMobile = ref(false)

// Weeks are picked by calendar week number ("KW 51"); other years get
// the year added to stay unambiguous ("KW 1 · 2027")
const weekOptions = computed(() =>
  entries.value.map((entry) => {
    const start = parseIsoDate(entry.start)
    const week = isoWeek(start)
    const thisYear = start.getFullYear() === new Date().getFullYear()
    return {
      label: thisYear ? `KW ${week}` : `KW ${week} · ${start.getFullYear()}`,
      value: start,
    }
  }),
)

async function load() {
  loading.value = true
  error.value = null
  empty.value = false
  try {
    if (hasArchive.value) {
      const entry = selectedEntry.value
      if (!entry) {
        items.value = []
        empty.value = true
        return
      }
      items.value = await fetchArchivedFeed(entry)
    } else {
      items.value = await fetchFeed(period.value)
    }
  } catch (err) {
    error.value =
      'Der Rückblick konnte nicht geladen werden. Vielleicht besteht gerade keine Verbindung – bitte erneut versuchen.'
    toast.add({
      severity: 'warn',
      summary: 'Laden fehlgeschlagen',
      detail: String(err.message || err),
      life: 4000,
    })
  } finally {
    loading.value = false
  }
}

// Mark days covered by a digest with a small dot
function hasDigest(day) {
  const date = new Date(day.year, day.month, day.day, 12)
  return Boolean(entryForDate(period.value, date, entries.value))
}

// Card title with the German range instead of the feed's ISO title
const cardTitle = computed(() => {
  const entry = selectedEntry.value
  if (entry) {
    const range = formatRange(period.value, entry.start, entry.end)
    if (period.value === 'weekly') {
      return `${activePeriod.value.heading} KW ${isoWeek(
        parseIsoDate(entry.start),
      )}: ${range}`
    }
    return `${activePeriod.value.heading}: ${range}`
  }
  return items.value[0]?.title ?? ''
})

watch([period, pickedDate], load)
onMounted(async () => {
  isMobile.value = window.matchMedia('(pointer: coarse)').matches
  archiveIndex.value = await fetchArchiveIndex()
  pickedDate.value = entries.value.length
    ? parseIsoDate(entries.value[0].start)
    : null
  load()
})
</script>

<template>
  <div class="page">
    <header class="header">
      <div class="brand">
        <h1>Flens<span class="accent">News</span></h1>
        <p class="subtitle">
          Ratsinfos aus Flensburg – kompakt aufbereitet von Flenski
        </p>
      </div>
      <Button
        icon="pi pi-refresh"
        :loading="loading"
        aria-label="Aktualisieren"
        rounded
        text
        severity="secondary"
        @click="load"
      />
    </header>

    <SelectButton
      v-model="period"
      :options="PERIODS"
      option-label="label"
      option-value="value"
      :allow-empty="false"
      class="period-select"
      aria-label="Zeitraum wählen"
    />

    <p class="hint">
      Wähle {{ period === 'daily' ? 'einen Tag' : period === 'weekly' ? 'eine Kalenderwoche' : 'einen Monat' }},
      zu dem du den Rückblick sehen möchtest.
    </p>

    <!-- Weeks: selection by calendar week number -->
    <Select
      v-if="period === 'weekly'"
      v-model="pickedDate"
      :options="weekOptions"
      option-label="label"
      option-value="value"
      :disabled="!hasArchive"
      placeholder="Kalenderwoche wählen"
      class="date-picker"
      aria-label="Kalenderwoche wählen"
    />

    <!-- Days and months: calendar -->
    <DatePicker
      v-else
      v-model="pickedDate"
      :view="period === 'monthly' ? 'month' : 'date'"
      :locale="DE_LOCALE"
      date-format="dd.mm.yy"
      :min-date="minDate"
      :max-date="maxDate"
      :disabled="!hasArchive"
      :touch-ui="isMobile"
      :show-icon="true"
      placeholder="Datum wählen"
      fluid
      class="date-picker"
      aria-label="Datum wählen"
    >
      <template #date="slotProps">
        <span :class="{ 'has-digest': hasDigest(slotProps.date) }">
          {{ slotProps.date.day }}
        </span>
      </template>
    </DatePicker>

    <Message severity="info" :closable="false" class="disclaimer">
      Diese Zusammenfassungen wurden von einer KI auf Basis von Dokumenten
      des Ratsinformationssystems erstellt und können Fehler enthalten.
    </Message>

    <main>
      <div v-if="loading" class="cards">
        <Card class="card">
          <template #title>
            <Skeleton width="70%" height="1.5rem" />
          </template>
          <template #subtitle>
            <Skeleton width="40%" height="1rem" />
          </template>
          <template #content>
            <Skeleton
              v-for="n in 4"
              :key="n"
              class="skelet"
              height="1rem"
              :width="n === 4 ? '60%' : '100%'"
            />
          </template>
        </Card>
      </div>

      <div v-else-if="error" class="cards error-box">
        <Message severity="warn" :closable="false">{{ error }}</Message>
        <Button
          label="Erneut versuchen"
          icon="pi pi-replay"
          outlined
          @click="load"
        />
      </div>

      <div v-else-if="empty" class="cards">
        <Message severity="info" :closable="false">
          Für {{ period === 'daily' ? 'diesen Tag' : period === 'weekly' ? 'diese Woche' : 'diesen Monat' }}
          liegt noch kein Rückblick vor. Tage mit Rückblick sind im Kalender
          mit einem Punkt markiert.
        </Message>
      </div>

      <div v-else class="cards">
        <Card
          v-for="item in items"
          :key="item.guid || item.title"
          class="card"
        >
          <template #title>{{ items.length === 1 ? cardTitle : item.title }}</template>
          <template #subtitle>
            <div class="meta">
              <Tag
                :value="activePeriod.heading"
                severity="secondary"
                class="meta-tag"
              />
              <span v-if="formatDate(item.pubDate)" class="meta-date">
                <i class="pi pi-calendar"></i>
                Stand: {{ formatDate(item.pubDate) }}
              </span>
            </div>
          </template>
          <template #content>
            <!-- The digest HTML comes from our own feed generator
                 (scripts/generate_rss.py), not from user input. -->
            <!-- eslint-disable-next-line vue/no-v-html -->
            <div class="digest" v-html="item.description"></div>
          </template>
        </Card>
      </div>
    </main>

    <footer class="footer">
      <p>
        Quelle:
        <a
          href="https://ratsinfo.flensburg.de"
          target="_blank"
          rel="noopener"
          >Ratsinformationssystem der Stadt Flensburg</a
        >
      </p>
      <p>
        Rückblicke automatisch recherchiert von
        <a
          href="https://rssflenski.hendrikgoebel.de"
          target="_blank"
          rel="noopener"
          >Flenski</a
        >. Alle Angaben ohne Gewähr.
      </p>
    </footer>
  </div>
</template>
