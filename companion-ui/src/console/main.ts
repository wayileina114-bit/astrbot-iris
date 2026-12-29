import { slide, count } from '../../../dashboard/src/utils/livingMotion';
import { createApp } from 'vue';
import '@shared/tokens.css';
import { applyTheme, detectInitialTheme } from '@shared/bridge';
import { announceBuildMeta, installPreloadErrorRecovery } from '@shared/preloadRecovery';
import App from './App.vue';

declare const __IRIS_BUILD_ID__: string;

installPreloadErrorRecovery('companion');
announceBuildMeta('companion', typeof __IRIS_BUILD_ID__ === 'string' ? __IRIS_BUILD_ID__ : 'dev');

applyTheme(detectInitialTheme());
createApp(App).directive('slide', slide).directive('count', count).mount('#app');
