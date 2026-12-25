import { slide, count } from '../../../dashboard/src/utils/livingMotion';
import { createApp } from 'vue';
import '@shared/tokens.css';
import { applyTheme, detectInitialTheme } from '@shared/bridge';
import RoutingApp from './RoutingApp.vue';

applyTheme(detectInitialTheme());
createApp(RoutingApp).directive('slide', slide).directive('count', count).mount('#app');
