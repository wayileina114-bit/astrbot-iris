import { computed, type Ref } from "vue";

export interface UseSmoothCaretOptions {
  isComposing: Ref<boolean>;
  disabled: Ref<boolean>;
  textSource: Ref<string>;
}

/**
 * Native-caret compatibility shim.
 *
 * Mirror-DOM caret measurement previously forced synchronous style + layout
 * reflows on every keystroke. Callers now rely on the native textarea caret
 * (styled via CSS `caret-color`) with zero per-keystroke DOM measurements.
 */
export function useSmoothCaret(
  _textareaRef: Ref<HTMLTextAreaElement | null>,
  _options: UseSmoothCaretOptions,
) {
  const caretActive = computed(() => false);
  const caretMoving = computed(() => false);
  const caretSnapping = computed(() => true);
  const caretStyle = computed<Record<string, string>>(() => ({}));

  return {
    caretActive,
    caretMoving,
    caretSnapping,
    caretStyle,
    syncCaret: (_instant?: boolean) => {},
  };
}
