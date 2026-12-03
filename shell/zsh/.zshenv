# claude-tabs: обёртка zsh для панели, где после восстановления запускается программа
# из правил (docs/design.md, «Третья итерация»). Помощник вкладки направил ZDOTDIR
# сюда. Порядок:
# 1. До любых файлов пользователя: аргументы программы читаются из файла (каждый
#    завершён нулевым байтом — данные, без разбора оболочкой) в неэкспортируемую
#    переменную, служебные переменные окружения снимаются, функция запуска
#    определяется (до .zshrc, чтобы её тело не задели псевдонимы пользователя).
# 2. Возвращается ZDOTDIR пользователя, читается его .zshenv.
# 3. ZDOTDIR снова указывает сюда, чтобы zsh прочитал .zshrc обёртки: тот вернёт
#    ZDOTDIR, прочитает .zshrc пользователя и поставит одноразовый запуск.
typeset -ga __ct_cmd
__ct_cmd=()
if [[ -n ${CLAUDE_TABS_ARGV-} && -r ${CLAUDE_TABS_ARGV} ]]; then
  while IFS= builtin read -r -d '' __ct_a; do __ct_cmd+=("$__ct_a"); done < "$CLAUDE_TABS_ARGV"
fi
typeset -g __ct_dir=${CLAUDE_TABS_DIR-}
typeset -g __ct_wrap_dir=$ZDOTDIR
unset CLAUDE_TABS_ARGV CLAUDE_TABS_DIR __ct_a
# Один раз перед первым приглашением: команда — в историю (повтор: стрелка вверх),
# переход в папку панели (не вышло — программа не запускается: относительные имена
# файлов значили бы другое), запуск обычным заданием этой оболочки (Ctrl+Z, fg).
# Уборка — до запуска: после Ctrl+Z продолжение функции идёт в копии оболочки.
__ct_run() {
  emulate -L zsh
  precmd_functions=(${precmd_functions:#__ct_run})
  (( ${#__ct_cmd} )) || return 0
  local -a cmd
  cmd=("${__ct_cmd[@]}")
  local dir=$__ct_dir
  unset __ct_cmd __ct_dir
  builtin print -rs -- "${(j: :)${(@q-)cmd}}"
  if [[ -n $dir ]]; then
    builtin cd -q -- "$dir" || return 0
  fi
  command -- "${cmd[@]}"
}
if (( ${+CLAUDE_TABS_USER_ZDOTDIR} )); then
  ZDOTDIR=$CLAUDE_TABS_USER_ZDOTDIR
else
  unset ZDOTDIR
fi
unset CLAUDE_TABS_USER_ZDOTDIR
[[ -r ${ZDOTDIR:-$HOME}/.zshenv ]] && builtin source -- "${ZDOTDIR:-$HOME}/.zshenv"
if [[ -o interactive ]]; then
  typeset -g __ct_user_zdotdir_set=${+ZDOTDIR}
  typeset -g __ct_user_zdotdir=${ZDOTDIR-}
  ZDOTDIR=$__ct_wrap_dir
fi
unset __ct_wrap_dir
