import { useCallback, useState } from 'react'
import { PROJECT_INTRO_DISMISSED_KEY } from './storage'

export function ProjectIntro({
  eligible,
  onOpenWorkers,
}: {
  eligible: boolean
  onOpenWorkers?: () => void
}) {
  // N20: a one-paragraph intro at the top of 项目, only while there is no repository yet.
  // Once the owner closes it (or a repository exists) it stays out of the way.
  const [projectIntroDismissed, setProjectIntroDismissed] = useState(() => {
    try { return localStorage.getItem(PROJECT_INTRO_DISMISSED_KEY) === 'true' } catch { return false }
  })
  const dismissProjectIntro = useCallback(() => {
    setProjectIntroDismissed(true)
    try { localStorage.setItem(PROJECT_INTRO_DISMISSED_KEY, 'true') } catch { /* storage unavailable */ }
  }, [])
  if (!eligible || projectIntroDismissed) return null

  return (
    <section className="sup-intro" role="region" aria-label="项目是做什么的">
      <button type="button" className="sup-intro-close" aria-label="关闭说明" onClick={dismissProjectIntro}>×</button>
      <p>
        「项目」把你电脑上的 Git <strong>仓库</strong>（就是项目文件夹）登记进来，再为它建出一个或多个<strong>工作目录</strong>。
        每个工作目录是项目的一份独立副本，改动不会碰到主分支，确认后再合并。
      </p>
      <p>
        也可以只写一个名称，点「新建项目」。Conveyor 会在服务器托管的位置创建一个空的 Git 仓库，并准备一份可写的独立工作目录。不用填写服务器上的文件夹路径。
      </p>
      <p>
        要真的动手改代码，还需要一个<strong>可用的执行者</strong>（已经装好并登录）。
        {onOpenWorkers && <> <button type="button" className="sup-intro-link" onClick={onOpenWorkers}>去执行者页</button></>}
      </p>
    </section>
  )
}
