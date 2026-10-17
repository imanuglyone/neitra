!define NEITRA_HOOK_FILE_DIR "${__FILEDIR__}"
Var NeitraPreviousVersion

; Update only Neitra's shortcuts in place. Keeping their targets and other
; metadata intact avoids changing how existing shortcuts launch the app.
!macro NeitraSetShortcutIcon shortcut icon
  StrCpy $R9 "${shortcut}"
  StrCpy $R8 0
  !insertmacro ComHlpr_CreateInProcInstance ${CLSID_ShellLink} ${IID_IShellLink} r0 ""
  ${If} $0 P<> 0
    ${IUnknown::QueryInterface} $0 '("${IID_IPersistFile}",.r1)'
    ${If} $1 P<> 0
      ${IPersistFile::Load} $1 '("$R9", ${STGM_READWRITE})i.r2'
      ${If} $2 < 0
        StrCpy $R8 1
      ${Else}
        ${IShellLink::SetIconLocation} $0 '("${icon}",0)i.r2'
        ${If} $2 < 0
          StrCpy $R8 2
        ${Else}
          ${IPersistFile::Save} $1 '("$R9",1)i.r2'
          ${If} $2 < 0
            StrCpy $R8 3
          ${Else}
            System::Call 'shell32::SHChangeNotify(i 0x00002000, i 0x0005, w "$R9", p 0)'
          ${EndIf}
        ${EndIf}
      ${EndIf}
      ${IUnknown::Release} $1 ""
    ${Else}
      StrCpy $R8 4
    ${EndIf}
    ${IUnknown::Release} $0 ""
  ${Else}
    StrCpy $R8 5
  ${EndIf}
  ${If} $R8 != 0
    Abort "Could not refresh the icon for shortcut $R9."
  ${EndIf}
!macroend

!macro NSIS_HOOK_PREINSTALL
  ReadRegStr $NeitraPreviousVersion SHCTX "${UNINSTKEY}" "DisplayVersion"
!macroend

!macro NSIS_HOOK_POSTINSTALL
  ; A versioned path makes the shell select the new icon after upgrades even
  ; when Windows has cached the previous shortcut or executable icon.
  SetOutPath "$INSTDIR"
  ${If} $NeitraPreviousVersion != ""
  ${AndIf} $NeitraPreviousVersion != "${VERSION}"
    Delete "$INSTDIR\neitra-icon-$NeitraPreviousVersion.ico"
  ${EndIf}
  File /oname=neitra-icon-${VERSION}.ico "${NEITRA_HOOK_FILE_DIR}\..\icons\icon.ico"

  !if "${STARTMENUFOLDER}" != ""
    StrCpy $0 "$SMPROGRAMS\$AppStartMenuFolder\${PRODUCTNAME}.lnk"
  !else
    StrCpy $0 "$SMPROGRAMS\${PRODUCTNAME}.lnk"
  !endif
  IfFileExists "$0" neitra_startmenu_icon_exists neitra_startmenu_icon_done
  neitra_startmenu_icon_exists:
    !insertmacro NeitraSetShortcutIcon "$0" "$INSTDIR\neitra-icon-${VERSION}.ico"
  neitra_startmenu_icon_done:

  StrCpy $0 "$DESKTOP\${PRODUCTNAME}.lnk"
  IfFileExists "$0" neitra_desktop_icon_exists neitra_desktop_icon_done
  neitra_desktop_icon_exists:
    !insertmacro NeitraSetShortcutIcon "$0" "$INSTDIR\neitra-icon-${VERSION}.ico"
  neitra_desktop_icon_done:
!macroend

!macro NSIS_HOOK_PREUNINSTALL
  Delete "$INSTDIR\neitra-icon-${VERSION}.ico"
!macroend
