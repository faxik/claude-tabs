# claude-tabs: вторая половина обёртки zsh (первая — .zshenv рядом).
if (( __ct_user_zdotdir_set )); then
  ZDOTDIR=$__ct_user_zdotdir
else
  unset ZDOTDIR
fi
unset __ct_user_zdotdir __ct_user_zdotdir_set
[[ -r ${ZDOTDIR:-$HOME}/.zshrc ]] && builtin source -- "${ZDOTDIR:-$HOME}/.zshrc"
# В конец: сначала отработают хуки пользователя (direnv, mise и т. п.), как перед
# обычной командой.
(( ${#__ct_cmd} )) && precmd_functions+=(__ct_run)
