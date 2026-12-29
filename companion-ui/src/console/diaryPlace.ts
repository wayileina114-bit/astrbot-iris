import type { InjectionKey, Ref } from 'vue';

// One position per console instance. Never persist diary contents or titles.
export interface DiaryPlace {
  id: string;
  revision: number;
  fraction: number;
  size: number;
}

export const diaryPlaceKey: InjectionKey<Ref<DiaryPlace | undefined>> = Symbol('diary-place');
