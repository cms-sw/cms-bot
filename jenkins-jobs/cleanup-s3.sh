#!/bin/bash -e
s3bucket="s3://cmsrep"
s3cmd="$1"
if [ ! -x "${s3cmd}" ] ; then
  echo "ERROR: No such file: $s3cmd"
  exit 1
fi
days_to_keep="$2"
[ "$2" == "" ] && days_to_keep=60
[ ${days_to_keep} -lt 30 ] && days_to_keep=30
threshold=$(date -d "$days_to_keep days ago" '+%Y-%m-%d')
xthreshold=$(date -d "2 days ago" '+%Y-%m-%d')
del=0
MAX_JOBS=8
ERR=0
$s3cmd ls -r ${s3bucket}/.meta_data/store/ | sort -n > keep_files.txt
tfiles=$(grep '/.meta_data/store/' keep_files.txt | wc -l)
[ ${tfiles} -eq 0 ] && exit 1
echo "Total files : ${tfiles}"
for arch in $($s3cmd ls ${s3bucket}/store/ | grep '^\s\s*DIR\s' | sed "s|.*${s3bucket}/store/||;s|/*$||" | sort) ; do
  $s3cmd ls ${s3bucket}/store/${arch}/ | sort -n > all_files.txt
  cat all_files.txt | grep -v '\.sig$' > files.txt
  cat all_files.txt | grep    '\.sig$' > sig.txt
  rm -f all_files.txt
  echo "Working on $arch .... $(cat files.txt | wc -l) / $(cat sig.txt | wc -l) / $(grep "/.meta_data/store/${arch}/" keep_files.txt | wc -l)"
  adel=0
  kept=0
  # Delete all packages which are not in meta_data
  while read -r date time size url; do
    rpm=$(echo "${url}" | sed 's|.*/||')
    if ! grep -q "/${rpm}.sig" sig.txt ; then
      echo "  ==> ERROR: Missing store/${arch}/${rpm}.sig"
      ERR=1
    fi
    if [[ "$date" > "${xthreshold}" ]] ; then break ; fi
    if ! grep -q "/${rpm}" keep_files.txt ; then
      while [ $(jobs -p | wc -l) -ge ${MAX_JOBS} ]; do sleep 0.2 ; done
      echo "  ==> No ref in meta data: $rpm"
      $s3cmd rm ${s3bucket}/store/${arch}/${rpm} &
      $s3cmd rm ${s3bucket}/store/${arch}/${rpm}.sig &
      let del=$del+1
      let adel=$adel+1
    fi
  done < files.txt
  #Delete all signature files which do not have corresponding package file
  while read -r date time size url; do
    if [[ "$date" > "${xthreshold}" ]] ; then break ; fi
    rpm=$(echo ${url} | sed 's|.*/||;s|\.sig$||')
    if ! grep -q "/${rpm}$" files.txt  ; then
      while [ $(jobs -p | wc -l) -ge ${MAX_JOBS} ]; do sleep 0.1 ; done
      $s3cmd rm ${s3bucket}/store/${arch}/${rpm}.sig &
    fi
  done < sig.txt
  rm -f sig.txt
  grep "/store/${arch}/" keep_files.txt > files.txt || true
  find /data/cmssw/repos/cms/${arch} -mindepth 2 -maxdepth 2 -name RPMS.json > rpms.txt || true
  while read -r date time size url; do
    if [[ "$date" > "${xthreshold}" ]] ; then break ; fi
    DEL_IT=""
    rpm=$(echo "${url}" | sed 's|.*/||')
    if [[ "$date" > "$threshold" ]] ; then
      for json in $(cat rpms.txt) ; do
        if grep -q "${rpm}" $json ; then
          DEL_IT="REPO"
          break
        fi
      done
    else
      DEL_IT="$date"
    fi
    if [ "${DEL_IT}" != "" ] ; then
      while [ $(jobs -p | wc -l) -ge ${MAX_JOBS} ]; do sleep 0.2 ; done
      echo "  ==> $DEL_IT: $rpm"
      $s3cmd rm ${s3bucket}/store/${arch}/${rpm} &
      $s3cmd rm ${s3bucket}/store/${arch}/${rpm}.sig &
      $s3cmd rm ${s3bucket}/.meta_data/store/${arch}/${rpm} &
      let del=$del+1
      let adel=$adel+1
    else
      let kept=$kept+1
    fi
  done < files.txt
  rm -f files.txt rpms.txt
  if [ $adel -gt 0 ] ; then
    echo "Architecture $arch: ${kept}/${adel} active/deleted"
  fi
done
wait
echo "Deleted $del files"
exit $ERR
