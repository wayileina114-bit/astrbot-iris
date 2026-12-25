<template>
    <div style="display: flex; flex-direction: column; height: 100%;">
        <div style="flex-grow: 1; display: flex; align-items: center; justify-content: center; flex-direction: column;">
            <div style="text-align: center; max-width: 600px;">
                <h1 class="font-weight-bold">{{ tm('hero.title') }}</h1>
                <p class="text-subtitle-1" style="color: var(--v-theme-secondaryText);">{{ tm('hero.subtitle') }}</p>
                <p class="text-body-2 mt-3" style="color: var(--v-theme-secondaryText);">
                    基于 AstrBot (AGPL-3.0) 修改 · AstrBot-Iris 对应源码
                    <a
                        href="https://github.com/wayileina114-bit/astrbot-iris"
                        target="_blank"
                        rel="noopener noreferrer"
                        style="color: rgb(var(--v-theme-primary)); text-decoration: none;"
                    >https://github.com/wayileina114-bit/astrbot-iris</a>
                </p>
                <div style="margin-top: 20px; display: flex; justify-content: center; flex-wrap: wrap; gap: 12px;">
                    <v-btn @click="open('https://github.com/wayileina114-bit/astrbot-iris')" color="primary" variant="flat" size="small"
                        prepend-icon="mdi-source-branch">
                        AstrBot-Iris 源码
                    </v-btn>
                    <v-btn @click="open('https://github.com/AstrBotDevs/AstrBot')" color="primary" variant="tonal" size="small"
                        prepend-icon="mdi-star">
                        {{ tm('hero.starButton') }}
                    </v-btn>
                    <v-btn @click="open('https://github.com/AstrBotDevs/AstrBot/issues')" color="secondary" size="small"
                        variant="tonal" prepend-icon="mdi-comment-question">
                        {{ tm('hero.issueButton') }}
                    </v-btn>
                </div>
            </div>
        </div>
    </div>

</template>

<script>
import { useCustomizerStore } from "@/stores/customizer";
import { useModuleI18n } from '@/i18n/composables';

export default {
    name: 'AboutPage',
    setup() {
        const { tm } = useModuleI18n('features/about');
        return { tm };
    },
    methods: {
        useCustomizerStore,
        open(url) {
            window.open(url, '_blank', 'noopener,noreferrer');
        }
    }
}
</script>