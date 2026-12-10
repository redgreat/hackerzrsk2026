<script setup lang="ts">
import { api } from '@/api'
import { useAuthStore } from '@/stores/auth'
import type { ScenarioCard } from '@/types'
import { showFailToast } from 'vant'
import { computed, onMounted, ref } from 'vue'

const auth = useAuthStore()
const scenarios = ref<ScenarioCard[]>([])
const loading = ref(true)
const filterBy = ref<'department' | 'tags'>('department')
const filterValue = ref('')
const options = computed(() => [...new Set(scenarios.value.flatMap(s => s[filterBy.value]))])
const visibleScenarios = computed(() => scenarios.value.filter(s =>
  !filterValue.value || s[filterBy.value].includes(filterValue.value),
))

onMounted(async () => {
  try {
    await auth.loadMe()
    scenarios.value = await api.scenarios()
  } catch (e) {
    showFailToast((e as Error).message)
  } finally {
    loading.value = false
  }
})
</script>

<template>
  <div class="page">
    <div class="hero">
      <div class="hello">你好，{{ auth.user?.name || '同学' }}</div>
      <div class="sub">按业务背景或练习类型筛选。选中场景后先了解目标，再和 AI 客户对练。</div>
      <RouterLink to="/intro" class="intro-link">项目介绍 <van-icon name="arrow" /></RouterLink>
    </div>

    <van-skeleton v-if="loading" :row="6" style="margin: 16px" />

    <div v-if="!loading" class="card filters">
      <label>
        <span>分类方式</span>
        <select v-model="filterBy" @change="filterValue = ''">
          <option value="department">业务背景</option>
          <option value="tags">练习类型</option>
        </select>
      </label>
      <label>
        <span>筛选</span>
        <select v-model="filterValue">
          <option value="">全部</option>
          <option v-for="option in options" :key="option" :value="option">{{ option }}</option>
        </select>
      </label>
    </div>

    <router-link v-for="s in visibleScenarios" :key="s.id" :to="`/scenario/${s.id}`" class="card scenario">
      <div class="row">
        <div class="avatar">{{ s.persona.name.slice(0, 1) }}</div>
        <div class="main">
          <div class="name">{{ s.id }} · {{ s.name }}</div>
          <div class="muted">{{ s.persona.name }} · {{ s.persona.role }}</div>
        </div>
        <van-icon name="arrow" color="#c9cdd4" />
      </div>
      <p class="summary">{{ s.summary }}</p>
      <div class="meta">
        <van-rate :model-value="s.difficulty" readonly size="12" color="#ff7d00" void-color="#e5e6eb" />
        <span class="muted">约 {{ s.estimated_minutes }} 分钟</span>
        <van-tag v-for="t in s.tags" :key="t" plain type="primary">{{ t }}</van-tag>
      </div>
    </router-link>

    <van-empty v-if="!loading && !visibleScenarios.length" description="暂无可用场景" />
  </div>
</template>

<style scoped>
.filters {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 220px));
  gap: 12px;
}
.filters label {
  display: grid;
  gap: 6px;
  min-width: 0;
  color: #4e5969;
  font-size: 13px;
  font-weight: 600;
}
.filters select {
  width: 100%;
  min-width: 0;
  min-height: 44px;
  padding: 0 10px;
  border: 1px solid #d6e2f3;
  border-radius: 10px;
  background-color: #f4f8ff;
  color: #1d3557;
  font: inherit;
  font-size: 16px;
}
.filters select:focus-visible {
  outline: 2px solid #1f6feb;
  outline-offset: 2px;
}
.hero {
  padding: 28px 20px 18px;
  background: linear-gradient(135deg, #1f6feb, #5b9bff);
  color: #fff;
  border-radius: 0 0 20px 20px;
}
.hello {
  font-size: 22px;
  font-weight: 600;
}
.sub {
  margin-top: 6px;
  opacity: 0.85;
}
.intro-link {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  margin-top: 12px;
  padding: 7px 12px;
  border: 1px solid #ffffff73;
  border-radius: 8px;
  color: inherit;
  text-decoration: none;
}
.scenario {
  display: block;
  color: inherit;
  text-decoration: none;
}
.row {
  display: flex;
  align-items: center;
  gap: 12px;
}
.avatar {
  width: 44px;
  height: 44px;
  border-radius: 50%;
  background: #e8f1ff;
  color: #1f6feb;
  font-size: 18px;
  font-weight: 600;
  line-height: 44px;
  text-align: center;
}
.main {
  flex: 1;
}
.name {
  font-size: 16px;
  font-weight: 600;
  margin-bottom: 2px;
}
.summary {
  margin: 10px 0;
  font-size: 14px;
  color: #4e5969;
}
.meta {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 8px;
}
</style>
