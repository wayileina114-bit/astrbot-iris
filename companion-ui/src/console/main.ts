import { slide, count } from '../../../dashboard/src/utils/livingMotion';
import { createApp } from 'vue';
import '@shared/tokens.css';
import { applyTheme, detectInitialTheme } from '@shared/bridge';
import App from './App.vue';

applyTheme(detectInitialTheme());
createApp(App).directive('slide', slide).directive('count', count).mount('#app');
