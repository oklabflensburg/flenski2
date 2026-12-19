<script setup>
import { computed, onMounted, ref, watch } from 'vue'
import SelectButton from 'primevue/selectbutton'
import Button from 'primevue/button'
import Card from 'primevue/card'
import Tag from 'primevue/tag'
import Message from 'primevue/message'
import Skeleton from 'primevue/skeleton'
import { useToast } from 'primevue/usetoast'
import { PERIODS, fetchFeed, formatDate } from './api'

const toast = useToast()

const period = ref('daily')
const activePeriod = computed(() =>
  PERIODS.find((p) => p.value === period.value),
)
const items = ref([])
const loading = ref(false)
const error = ref(null)

async function load() {
  loading.value = true
  error.value = null
  try {
    items.value = await fetchFeed(period.value)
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

watch(period, load)
onMounted(load)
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

    <p class="hint">{{ activePeriod.heading }} · {{ activePeriod.hint }}</p>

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

      <div v-else class="cards">
        <Card
          v-for="item in items"
          :key="item.guid || item.title"
          class="card"
        >
          <template #title>{{ item.title }}</template>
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
          <template v-if="item.link" #footer>
            <a :href="item.link" target="_blank" rel="noopener">
              <Button
                label="Im RSS-Feed ansehen"
                icon="pi pi-external-link"
                text
                size="small"
              />
            </a>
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
